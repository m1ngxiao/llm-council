"""Four-stage heterogeneous Forge development pipeline orchestrator.

Pipeline topology:
  Stage 1: 3-Vendor Blind Council (`Gemini 4 Carbon High` + `GPT-6.3 Astra Max` + `Claude Opus 5.5 High`)
  Stage 2: Implementation Blueprint Compiler (`Gemini 4 Neon XHigh` via `agy --mode=plan --json-schema`)
  Stage 3: Isolated Git Worktree High-Throughput Coding (`DeepSeek Flash Max` via `claude --bare -p`)
  Stage 4: Immutability-Locked Adversarial QA (`GPT-6.3 Astra Max` via `codex exec --output-schema`)
"""

from __future__ import annotations

import ast
import fnmatch
import inspect
import json
import os
import py_compile
import shutil
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from council.config import SeatConfig
from council.engine.orchestrator import (
    CouncilOrchestrator,
    InMemoryStorage,
    StorageProtocol,
)
from council.engine.probe import (
    EXCLUDED_SANDBOX_COPY_NAMES,
    EventCallback,
    HeartbeatCallback,
    ProbeSandboxRunner,
    ProviderProtocol,
    _copy_minimal_workspace,
    _run_git_command,
)
from council.process_utils import run_managed_process
from council.providers.cli_claude_coder import ClaudeCoderTurnResult
from council.schemas import (
    ChannelType,
    CodingIterationRecord,
    CouncilEvent,
    ForgeRunRecord,
    ImplementationBlueprint,
    OutcomeType,
    ParetoBias,
    PipelineStage,
    QAIterationRecord,
    QAVerdict,
    QAVerdictType,
    SeatRuntimeInfo,
    SessionStatus,
    SessionTrace,
    TokenUsage,
    utc_now_iso,
)

DEFAULT_FORGE_WORKTREE_CACHE = Path.home() / ".cache" / "llm-council" / "worktrees"

_TEST_FILENAME_PATTERNS: tuple[str, ...] = (
    "conftest.py",
    "test_*.py",
    "*_test.py",
    "*.test.ts",
    "*.test.tsx",
    "*.test.js",
    "*.test.jsx",
    "*.spec.ts",
    "*.spec.tsx",
    "*.spec.js",
    "*.spec.jsx",
    "*_test.go",
    "*_test.rs",
)

_SKIP_SNAPSHOT_DIRS: frozenset[str] = EXCLUDED_SANDBOX_COPY_NAMES | {
    ".tox",
    ".nox",
    "dist",
    "build",
    ".eggs",
}

_SKIP_SNAPSHOT_SUFFIXES: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".db-wal",
    ".db-shm",
    ".coverage",
)


@runtime_checkable
class CoderProviderProtocol(Protocol):
    """Protocol implemented by `ClaudeBareCoderProvider` (and test doubles)."""

    coder_model: str
    coder_effort: str
    remote_session_id: str | None
    usage: TokenUsage

    async def run_coding_turn(
        self,
        prompt: str,
        worktree_dir: Path,
        *,
        heartbeat: HeartbeatCallback | None = None,
        use_remote_session: bool = True,
    ) -> ClaudeCoderTurnResult: ...


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


def is_test_path(rel_path: str) -> bool:
    """Return True if `rel_path` belongs to a test suite directory or test file naming convention."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False

    lower_parts = [p.lower() for p in parts]
    if lower_parts[0] in {"tests", "test", "__tests__"}:
        return True
    if any(seg in {"tests", "__tests__"} for seg in lower_parts[:-1]):
        return True

    basename = lower_parts[-1]
    return any(fnmatch.fnmatch(basename, pat) for pat in _TEST_FILENAME_PATTERNS)


def _iter_worktree_files(worktree_dir: Path) -> list[tuple[str, Path]]:
    """Yield `(rel_posix_path, full_path)` for all trackable files in `worktree_dir`."""
    root = Path(worktree_dir).resolve()
    collected: list[tuple[str, Path]] = []
    for cur_dir, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in _SKIP_SNAPSHOT_DIRS and not d.endswith(".egg-info")
        )
        for fname in sorted(filenames):
            if fname == ".coverage" or fname.endswith(_SKIP_SNAPSHOT_SUFFIXES):
                continue
            full = Path(cur_dir) / fname
            if full.is_symlink():
                continue
            rel = full.relative_to(root).as_posix()
            collected.append((rel, full))
    return collected


def snapshot_protected_files(worktree_dir: Path) -> dict[str, bytes]:
    """Capture exact raw bytes of every non-test file in `worktree_dir` prior to Stage 4 QA."""
    snapshot: dict[str, bytes] = {}
    for rel, full in _iter_worktree_files(worktree_dir):
        if is_test_path(rel):
            continue
        try:
            snapshot[rel] = full.read_bytes()
        except OSError:
            continue
    return snapshot


def verify_and_revert_tampered_files(
    worktree_dir: Path,
    pre_snapshot: Mapping[str, bytes],
) -> list[str]:
    """Detect and immediately revert any unauthorized QA edits/creations/deletions outside test paths."""
    root = Path(worktree_dir).resolve()
    tampered: set[str] = set()

    current_protected: dict[str, Path] = {}
    for rel, full in _iter_worktree_files(root):
        if not is_test_path(rel):
            current_protected[rel] = full

    # 1. Check files that existed before QA: revert modifications or restore deletions
    for rel, original_bytes in pre_snapshot.items():
        target = root / rel
        if rel not in current_protected or not target.exists():
            tampered.add(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(original_bytes)
        else:
            try:
                now_bytes = target.read_bytes()
            except OSError:
                now_bytes = b""
            if now_bytes != original_bytes:
                tampered.add(rel)
                target.write_bytes(original_bytes)

    # 2. Check unauthorized new non-test files created by QA: remove them
    for rel, full in current_protected.items():
        if rel not in pre_snapshot:
            tampered.add(rel)
            try:
                full.unlink()
            except OSError:
                pass

    return sorted(tampered)


def _node_has_real_assertion(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, bool]:
    """Return `(has_real_assertion, has_only_trivial_true_assert)` for a `test_*` AST node."""
    real_assert_count = 0
    trivial_true_count = 0

    for child in ast.walk(fn_node):
        if isinstance(child, ast.Assert):
            test_expr = child.test
            if isinstance(test_expr, ast.Constant) and bool(test_expr.value) is True:
                trivial_true_count += 1
            else:
                real_assert_count += 1
        elif isinstance(child, ast.Call):
            func = child.func
            attr_name = ""
            if isinstance(func, ast.Attribute):
                attr_name = func.attr
            elif isinstance(func, ast.Name):
                attr_name = func.id
            if attr_name in {"raises", "warns", "fail"} or attr_name.startswith("assert"):
                real_assert_count += 1

    has_real = real_assert_count > 0
    only_trivial = (not has_real) and trivial_true_count > 0
    return has_real, only_trivial


def _node_swallows_all_exceptions(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if a test function wraps logic in `except ...: pass` swallowing assertion failures."""
    for child in ast.walk(fn_node):
        if isinstance(child, ast.Try):
            for handler in child.handlers:
                # Ignore explicit expected-exception tests that assert inside handler
                if len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass):
                    return True
    return False


def audit_added_tests_for_fake_green(
    worktree_dir: Path,
    candidate_test_files: Sequence[str],
) -> list[str]:
    """Static AST anti-cheat check preventing hollow `assert True` or `except: pass` fake tests."""
    root = Path(worktree_dir).resolve()
    flags: list[str] = []

    files_to_scan = list(candidate_test_files)
    if not files_to_scan:
        files_to_scan = [rel for rel, _ in _iter_worktree_files(root) if is_test_path(rel)]

    for rel in files_to_scan:
        norm = rel.replace("\\", "/").lstrip("./")
        if not norm.endswith(".py"):
            continue
        target = (root / norm).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            continue
        try:
            source = target.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=norm)
        except SyntaxError as exc:
            flags.append(f"{norm}:syntax_error({exc.msg})")
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                if _node_swallows_all_exceptions(node):
                    flags.append(f"{norm}::{node.name}:swallowed_exception_pass")
                has_real, only_trivial = _node_has_real_assertion(node)
                if only_trivial:
                    flags.append(f"{norm}::{node.name}:trivial_assert_true")
                elif not has_real:
                    flags.append(f"{norm}::{node.name}:zero_assertions")

    return flags


async def prepare_forge_worktree(
    workspace_dir: Path,
    session_id: str,
    *,
    worktree_root: Path | None = None,
    git_timeout_sec: float = 30.0,
) -> tuple[Path, str, bool]:
    """Create or idempotently reuse an isolated development Git worktree outside `workspace_dir`.

    Returns ``(worktree_dir, branch_name, attached_to_host_git)``.
    """
    resolved_ws = Path(workspace_dir).resolve()
    base_cache = Path(worktree_root).resolve() if worktree_root is not None else DEFAULT_FORGE_WORKTREE_CACHE
    base_cache.mkdir(parents=True, exist_ok=True)

    safe_sid = "".join(ch if (ch.isalnum() or ch in "-_") else "-" for ch in session_id)
    worktree_dir = base_cache / safe_sid
    branch_name = f"council/{safe_sid}"

    if worktree_dir.exists() and (worktree_dir / ".git").exists():
        is_linked = (worktree_dir / ".git").is_file()
        return (worktree_dir, branch_name, is_linked)

    if worktree_dir.exists():
        shutil.rmtree(worktree_dir, ignore_errors=True)

    # Check if host workspace is inside a Git repo with a valid HEAD commit
    rc_in, out_in, _ = await _run_git_command(
        ["rev-parse", "--is-inside-work-tree"],
        cwd=resolved_ws,
        timeout_sec=git_timeout_sec,
    )
    rc_head, _, _ = (
        await _run_git_command(["rev-parse", "--verify", "HEAD"], cwd=resolved_ws, timeout_sec=git_timeout_sec)
        if rc_in == 0 and out_in.lower() == "true"
        else (1, "", "")
    )
    rc_top, top_out, _ = (
        await _run_git_command(["rev-parse", "--show-toplevel"], cwd=resolved_ws, timeout_sec=git_timeout_sec)
        if rc_head == 0
        else (1, "", "")
    )

    if rc_top == 0 and top_out:
        git_root = Path(top_out).resolve()
        rc_wt, _, _ = await _run_git_command(
            ["worktree", "add", "-B", branch_name, str(worktree_dir), "HEAD"],
            cwd=git_root,
            timeout_sec=git_timeout_sec,
        )
        if rc_wt == 0 and worktree_dir.exists():
            try:
                rel_sub = resolved_ws.relative_to(git_root)
                effective_dir = (worktree_dir / rel_sub) if str(rel_sub) != "." else worktree_dir
            except ValueError:
                effective_dir = worktree_dir
            return (effective_dir if effective_dir.exists() else worktree_dir, branch_name, True)
        shutil.rmtree(worktree_dir, ignore_errors=True)

    # Non-Git workspace fallback: minimal copy + standalone baseline git repo for clean diffing
    _copy_minimal_workspace(resolved_ws, worktree_dir)
    await _run_git_command(["init", "-b", branch_name], cwd=worktree_dir, timeout_sec=git_timeout_sec)
    await _run_git_command(["config", "user.email", "council@local"], cwd=worktree_dir, timeout_sec=git_timeout_sec)
    await _run_git_command(["config", "user.name", "llm-council"], cwd=worktree_dir, timeout_sec=git_timeout_sec)
    await _run_git_command(["add", "-A"], cwd=worktree_dir, timeout_sec=git_timeout_sec)
    await _run_git_command(
        ["commit", "-m", "council-forge-baseline", "--allow-empty"],
        cwd=worktree_dir,
        timeout_sec=git_timeout_sec,
    )
    return (worktree_dir, branch_name, False)


async def capture_worktree_diff(
    worktree_dir: Path,
    *,
    git_timeout_sec: float = 30.0,
) -> tuple[list[str], str]:
    """Stage intent-to-add for untracked files and capture `(changed_files, unified_diff_text)`."""
    wt = Path(worktree_dir).resolve()
    rc_untracked, out_untracked, _ = await _run_git_command(
        ["ls-files", "--others", "--exclude-standard"],
        cwd=wt,
        timeout_sec=git_timeout_sec,
    )
    if rc_untracked == 0 and out_untracked:
        add_candidates = [
            line.strip()
            for line in out_untracked.splitlines()
            if line.strip()
            and not any(seg in _SKIP_SNAPSHOT_DIRS for seg in line.strip().replace("\\", "/").split("/"))
            and not line.strip().endswith(_SKIP_SNAPSHOT_SUFFIXES)
        ]
        if add_candidates:
            await _run_git_command(
                ["add", "-N", "--", *add_candidates],
                cwd=wt,
                timeout_sec=git_timeout_sec,
            )

    _, names_out, _ = await _run_git_command(
        ["diff", "--name-only", "HEAD"],
        cwd=wt,
        timeout_sec=git_timeout_sec,
    )
    changed_files = [
        line.strip().replace("\\", "/")
        for line in names_out.splitlines()
        if line.strip() and not line.strip().endswith(_SKIP_SNAPSHOT_SUFFIXES)
    ]

    _, diff_out, _ = await _run_git_command(
        ["diff", "--binary", "HEAD"],
        cwd=wt,
        timeout_sec=git_timeout_sec,
    )
    return (changed_files, diff_out)


async def run_worktree_static_checks(
    worktree_dir: Path,
    changed_files: Sequence[str],
    commands: Sequence[str] = (),
    timeout_sec: float = 120.0,
) -> tuple[bool, str]:
    """Run Python syntax check on changed `.py` files plus any blueprint `static_check_commands`."""
    wt = Path(worktree_dir).resolve()
    logs: list[str] = []
    all_ok = True

    py_files = [f for f in changed_files if f.endswith(".py") and (wt / f).is_file()]
    for rel_py in py_files:
        target = wt / rel_py
        try:
            py_compile.compile(str(target), doraise=True)
            logs.append(f"[py_compile OK] {rel_py}")
        except py_compile.PyCompileError as exc:
            all_ok = False
            logs.append(f"[py_compile FAIL] {rel_py}: {exc.msg}")

    # Run optional blueprint static check commands only if executable exists in PATH
    for raw_cmd in commands:
        cmd_str = raw_cmd.strip()
        if not cmd_str:
            continue
        shell_argv = (
            ["powershell", "-NoProfile", "-Command", cmd_str]
            if os.name == "nt"
            else ["sh", "-lc", cmd_str]
        )
        res = await run_managed_process(shell_argv, cwd=wt, timeout_sec=timeout_sec)
        snippet = (res.stdout + "\n" + res.stderr).strip()[:1200]
        if res.exit_code == 0 and not res.timed_out:
            logs.append(f"[check OK] {cmd_str}")
        else:
            all_ok = False
            logs.append(f"[check FAIL rc={res.exit_code}] {cmd_str}\n{snippet}")

    return (all_ok, "\n".join(logs).strip())


async def apply_forge_to_workspace(
    session_id: str,
    workspace_dir: Path,
    storage: StorageProtocol,
    *,
    out_dir: Path | None = None,
    war_room_template: str | None = None,
    allow_unverified: bool = False,
) -> dict[str, Any]:
    """Apply a verified Stage 4 PASS Forge worktree (or `final_diff`) onto `workspace_dir`."""
    trace = storage.load_session_trace(session_id)
    if trace is None or trace.forge is None:
        raise KeyError(f"Forge session not found: {session_id}")

    forge = trace.forge
    if forge.current_stage != PipelineStage.COMPLETED and not allow_unverified:
        raise ValueError(
            f"Session {session_id} has not passed Stage 4 QA (current_stage={forge.current_stage.value}). "
            "Pass allow_unverified=True only if you explicitly want to apply partial work."
        )

    ws = Path(workspace_dir).resolve()
    wt = Path(forge.worktree_dir).resolve() if forge.worktree_dir else None
    applied_files: list[str] = []
    deleted_files: list[str] = []

    if wt is not None and wt.exists():
        # Obtain exact changed & deleted status directly from worktree HEAD diff (immune to CRLF patch issues)
        _, name_status_out, _ = await _run_git_command(
            ["diff", "--name-status", "HEAD"],
            cwd=wt,
            timeout_sec=30.0,
        )
        for raw_line in name_status_out.splitlines():
            line = raw_line.strip()
            if not line or "\t" not in line:
                continue
            parts = line.split("\t")
            status_flag = parts[0].strip().upper()
            rel_path = parts[-1].strip().replace("\\", "/")
            if rel_path.endswith(_SKIP_SNAPSHOT_SUFFIXES):
                continue
            dst = (ws / rel_path).resolve()
            if not dst.is_relative_to(ws):
                continue

            if status_flag.startswith("D"):
                if dst.exists():
                    dst.unlink()
                    deleted_files.append(rel_path)
            else:
                src = (wt / rel_path).resolve()
                if src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    applied_files.append(rel_path)
    elif forge.final_diff.strip():
        patch_file = ws / f".council_apply_{session_id}.patch"
        try:
            patch_file.write_text(forge.final_diff, encoding="utf-8")
            rc, _, err = await _run_git_command(
                ["apply", "--whitespace=nowarn", str(patch_file)],
                cwd=ws,
                timeout_sec=30.0,
            )
            if rc != 0:
                raise RuntimeError(f"git apply failed: {err}")
            if forge.coding_iterations:
                applied_files = list(forge.coding_iterations[-1].changed_files)
        finally:
            patch_file.unlink(missing_ok=True)
    else:
        raise RuntimeError(f"No worktree or final_diff found for session {session_id}")

    forge.applied_to_workspace = True
    forge.applied_at = utc_now_iso()
    storage.save_forge_run(forge)
    storage.checkpoint_and_sync(
        session_id=session_id,
        out_dir=out_dir,
        war_room_template=war_room_template,
    )
    return {
        "session_id": session_id,
        "workspace_dir": str(ws),
        "applied_files": applied_files,
        "deleted_files": deleted_files,
        "applied_at": forge.applied_at,
    }


def _build_stage2_blueprint_prompt(
    *,
    question: str,
    trace: SessionTrace,
    design_flaw_feedback: str = "",
) -> str:
    adr_markdown = trace.final_markdown.strip()
    risks_lines: list[str] = []
    if trace.outcome and trace.outcome.residual_risks:
        for idx, r in enumerate(trace.outcome.residual_risks, start=1):
            risks_lines.append(f"{idx}. [{r.get('display_name', '')}] {r.get('residual_risk', '')}")
    risks_block = "\n".join(risks_lines) if risks_lines else "（按主方案边界测试覆盖）"

    feedback_block = ""
    if design_flaw_feedback.strip():
        feedback_block = (
            "\n\n## 【Stage 4 实测设计缺陷打回重编指令 — 必须修正接口契约】\n"
            f"{design_flaw_feedback.strip()}\n"
        )

    return (
        "【Stage 2：架构施工图与强类型契约编译（Gemini 4 Neon XHigh）】\n"
        f"原始开发需求：{question}\n\n"
        "以下是 Stage 1 三巨头去名盲审封板的终版架构共识（ADR）：\n\n"
        f"{adr_markdown}\n\n"
        "## 必须在测试矩阵中逐项覆盖的残余边界风险\n"
        f"{risks_block}"
        f"{feedback_block}\n\n"
        "执行准则：\n"
        "1. 只读探查当前代码仓库的相关文件、导入路径、现有数据模型与测试约定，严禁修改任何文件。\n"
        "2. 严格遵照 Stage 1 已敲定的架构主线，禁止推翻架构另搞一套或叠加缝合怪双写层。\n"
        "3. 输出严格符合 ImplementationBlueprint JSON Schema 的施工图 JSON：\n"
        "   - `target_files`：精确到相对路径、操作类型 (`modify`/`create`/`delete`)、类/函数签名与分步修改指令；\n"
        "   - `invariants`：编码器严禁破坏的不变量（如零明文密钥、幂等约束、向后兼容接口）；\n"
        "   - `accepted_tradeoffs`：提炼 ADR 中已明确接受的工程取舍（供 Stage 4 测试官豁免锚定）；\n"
        "   - `verification_matrix`：针对核心需求与上述残余风险的具体测试用例规格；\n"
        "   - `static_check_commands` 与 `test_commands`：适合本仓库执行的真实检查与测试命令（如 `uv run pytest -q`）。"
    )


def _build_stage3_coding_prompt(
    *,
    question: str,
    blueprint: ImplementationBlueprint,
    worktree_dir: Path,
    iteration_num: int,
    qa_failure_feedback: QAIterationRecord | None = None,
) -> str:
    bp_json = json.dumps(blueprint.model_dump(mode="json"), ensure_ascii=False, indent=2)
    if iteration_num == 1 or qa_failure_feedback is None:
        return (
            f"【Stage 3 · 第 {iteration_num} 轮隔离沙箱编码实现】\n"
            f"当前隔离工作树目录：{worktree_dir}\n"
            f"开发任务：{question}\n\n"
            "请严格按照以下 Stage 2 架构师编译的 `ImplementationBlueprint` JSON 完成业务代码编写：\n"
            f"```json\n{bp_json}\n```\n\n"
            "编码规范：\n"
            "1. 仅在当前工作树目录内修改或新增 `target_files` 涉及的业务实现文件，保持代码精炼、类型严谨。\n"
            "2. 严格遵守 `invariants` 中的所有不变量约束，严禁硬编码假数据或留空 `TODO/pass` 桩代码。\n"
            "3. 编码完成后自行运行语法/类型静态检查确认 0 语法错误（最终对抗验收测试将由 Stage 4 独立测试官编写并执行），最后简明汇报变更摘要。"
        )

    verdict = qa_failure_feedback.verdict
    defects = "\n".join(f"- {d}" for d in verdict.defect_details) or f"- {verdict.summary}"
    tamper_note = ""
    if qa_failure_feedback.src_tamper_detected:
        tamper_note = (
            f"\n注意：测试阶段曾检测到非测试文件 ({', '.join(qa_failure_feedback.tampered_files_reverted)}) "
            "被测改分离锁回滚，请在业务源码中正式完成对应修复。\n"
        )
    return (
        f"【Stage 3 · 第 {iteration_num} 轮缺陷热修（响应 Stage 4 对抗测试打回）】\n"
        f"工作树目录：{worktree_dir}\n"
        f"上一轮 QA 判定：`{verdict.verdict.value}` — {verdict.summary}\n"
        f"{tamper_note}\n"
        "## 检出的具体缺陷清单\n"
        f"{defects}\n\n"
        "## 测试失败终端输出摘录\n"
        f"```text\n{verdict.test_output_excerpt}\n```\n\n"
        "## 修复指引\n"
        f"{verdict.fix_instructions or '请定位根因并修复业务代码，确保不破坏施工图不变量且通过工作树内现有全部测试。'}\n\n"
        "请在当前工作树中精准修复上述业务代码缺陷，可运行测试命令验证绿灯（但严禁通过删改或弱化 `tests/` 中的断言来蒙混过关！）。"
    )


def _build_stage4_qa_prompt(
    *,
    question: str,
    trace: SessionTrace,
    blueprint: ImplementationBlueprint,
    coding_record: CodingIterationRecord,
    worktree_dir: Path,
    iteration_num: int,
) -> str:
    tradeoffs = "\n".join(f"- {t}" for t in blueprint.accepted_tradeoffs) or "- 以 Stage 1 ADR 已声明接受的取舍为准"
    invariants = "\n".join(f"- {inv}" for inv in blueprint.invariants) or "- 保持向后兼容与类型安全"
    risks_lines: list[str] = []
    if trace.outcome and trace.outcome.residual_risks:
        for r in trace.outcome.residual_risks:
            risks_lines.append(f"- [{r.get('display_name', '')}] {r.get('residual_risk', '')}")
    risks_text = "\n".join(risks_lines) or "- 核查并发、空输入、异常路径与边界条件"

    v_matrix = json.dumps(
        [v.model_dump(mode="json") for v in blueprint.verification_matrix],
        ensure_ascii=False,
        indent=2,
    )
    suggested_cmds = ", ".join(blueprint.test_commands) if blueprint.test_commands else "uv run pytest -q"
    diff_preview = coding_record.diff_text[:24_000]
    if len(coding_record.diff_text) > 24_000:
        diff_preview += "\n... [diff truncated; inspect files directly in worktree]"

    return (
        f"【Stage 4 · 第 {iteration_num} 轮异构对抗测试与红队验收（GPT-6.3 Astra Max）】\n"
        f"隔离工作树目录：{worktree_dir}\n"
        f"原始需求：{question}\n\n"
        "## 【测改分离物理铁律 — 违者系统自动回滚判负】\n"
        "1. **绝对禁止修改、创建或删除任何非测试业务源码文件**（例如 `src/`、配置文件等受 SHA-256 快照锁保护的文件）！\n"
        "2. 你**只允许在 `tests/` 目录下新增或补充真实对抗性测试文件**，并在工作树中真实执行测试套件（推荐命令：`{suggested_cmds}`）。\n"
        "3. 严禁编写 `assert True`、空测试或用 Mock 把核心被测逻辑全部替换掉的假绿灯测试。\n\n"
        "## 【ADR 已签字豁免的架构取舍（不得因以下已豁免项卡死放行）】\n"
        f"{tradeoffs}\n\n"
        "## 严禁违反的不变量（Invariants）\n"
        f"{invariants}\n\n"
        "## 必须逐条写测试或实测核销的残余边界风险（Residual Risks）\n"
        f"{risks_text}\n\n"
        "## Stage 2 施工图要求覆盖的测试矩阵\n"
        f"```json\n{v_matrix}\n```\n\n"
        "## Stage 3 编码器本轮提交的变更 Diff\n"
        f"```diff\n{diff_preview}\n```\n\n"
        "请编写针对性的边界与破坏性测试用例、真实运行测试命令，并输出严格符合 QAVerdict JSON Schema 的裁决：\n"
        "- `PASS`：存量测试 + 新增边界测试 100% 真实运行绿灯，且无违背不变量或契约的缺陷；\n"
        "- `FAIL_IMPLEMENTATION_BUG`：业务代码实现存在 Bug、测试报错、漏处理边界或违背不变量（请在 `defect_details` 与 `fix_instructions` 给出精确文件行号与堆栈）；\n"
        "- `FAIL_DESIGN_FLAW`：仅当实测证明 Stage 2 施工图的接口签名/契约本身自相矛盾无法实现时使用。"
    ).replace("{suggested_cmds}", suggested_cmds)


class ForgePipelineOrchestrator:
    """End-to-end 4-stage heterogeneous multi-model software engineering pipeline."""

    def __init__(
        self,
        *,
        review_providers: Sequence[ProviderProtocol] | Mapping[str, ProviderProtocol],
        architect_provider: ProviderProtocol,
        coder_provider: CoderProviderProtocol,
        qa_provider: ProviderProtocol,
        storage: StorageProtocol | None = None,
        probe_runner: ProbeSandboxRunner | None = None,
        event_callback: EventCallback | None = None,
        worktree_root: Path | None = None,
    ) -> None:
        self.storage: StorageProtocol = storage if storage is not None else InMemoryStorage()
        self.event_callback = event_callback
        self.architect_provider = architect_provider
        self.coder_provider = coder_provider
        self.qa_provider = qa_provider
        self.worktree_root = worktree_root

        # Suppress Stage 1's premature `session_completed` SSE event so live War Room streams through Stage 4.
        async def _stage1_event_bridge(event: CouncilEvent) -> None:
            if event.event_type == "session_completed":
                return
            await self._emit(event)

        self.council_orchestrator = CouncilOrchestrator(
            providers=review_providers,
            storage=self.storage,
            probe_runner=probe_runner,
            event_callback=_stage1_event_bridge,
        )

    async def _emit(self, event: CouncilEvent) -> None:
        if self.event_callback is None:
            return
        await _maybe_await(self.event_callback(event))

    def _make_heartbeat(self, session_id: str, round_num: int = 0) -> HeartbeatCallback:
        async def _cb(seat_id: str, message: str) -> None:
            await self._emit(
                CouncilEvent(
                    event_type="seat_heartbeat",
                    session_id=session_id,
                    round_num=round_num,
                    seat_id=seat_id,
                    payload={"message": message},
                )
            )

        return _cb

    def _upsert_pipeline_actor_usage(
        self,
        *,
        session_id: str,
        seat_id: str,
        display_name: str,
        cli_type: str,
        model_id: str,
        role_title: str,
        remote_session_id: str | None,
        usage: TokenUsage,
    ) -> None:
        self.storage.upsert_seat_session(
            session_id,
            SeatRuntimeInfo(
                seat_id=seat_id,
                display_name=display_name,
                cli_type=cli_type,
                model_id=model_id,
                role_title=role_title,
                remote_session_id=remote_session_id,
                usage=usage.model_copy(deep=True),
            ),
        )

    async def run_pipeline(
        self,
        *,
        question: str,
        workspace_dir: Path,
        preset: str = "trinity-max",
        pareto_bias: ParetoBias | str = ParetoBias.LONG_HORIZON_COHESION,
        max_rounds: int = 6,
        max_fix_loops: int = 3,
        pause_on_pareto: bool = False,
        pause_after_stage1: bool = False,
        pause_after_blueprint: bool | None = None,
        blueprint_feedback: str = "",
        session_id: str | None = None,
        random_seed: str | None = None,
        out_dir: Path | None = None,
        war_room_template: str | None = None,
        resuming: bool = False,
    ) -> SessionTrace:
        """Execute Stages 1 -> 2 -> 3 <-> 4 (or resume idempotently from any paused checkpoint)."""
        sid = session_id or f"forge-{uuid.uuid4().hex[:12]}"
        resolved_ws = Path(workspace_dir).resolve()
        bias_val = pareto_bias.value if isinstance(pareto_bias, ParetoBias) else str(pareto_bias)

        existing_trace = self.storage.load_session_trace(sid)
        resumed_from_stage1_pause = (
            existing_trace is not None
            and existing_trace.status
            in {SessionStatus.PAUSED_PARETO_APPROVAL, SessionStatus.PAUSED_STAGE1_APPROVAL}
        )
        resumed_from_blueprint_pause = (
            existing_trace is not None
            and existing_trace.status == SessionStatus.PAUSED_BLUEPRINT_APPROVAL
        )

        forge = (
            existing_trace.forge.model_copy(deep=True)
            if (existing_trace is not None and existing_trace.forge is not None)
            else ForgeRunRecord(
                session_id=sid,
                enabled=True,
                current_stage=PipelineStage.STAGE1_COUNCIL,
                architect_model=self.architect_provider.seat.model_id,
                architect_effort=self.architect_provider.seat.effort,
                coder_model=self.coder_provider.coder_model,
                coder_effort=self.coder_provider.coder_effort,
                qa_model=self.qa_provider.seat.model_id,
                qa_effort=self.qa_provider.seat.effort,
                max_fix_loops=max(1, int(max_fix_loops)),
                pause_on_pareto=bool(pause_on_pareto),
                pause_after_stage1=bool(pause_after_stage1),
                pause_after_blueprint=bool(pause_after_blueprint) if pause_after_blueprint is not None else False,
            )
        )

        if pause_after_stage1:
            forge.pause_after_stage1 = True
        if pause_after_blueprint is not None:
            effective_pause_blueprint = bool(pause_after_blueprint)
            forge.pause_after_blueprint = effective_pause_blueprint
        elif resumed_from_blueprint_pause:
            effective_pause_blueprint = False
        else:
            effective_pause_blueprint = bool(forge.pause_after_blueprint)

        if not resuming or existing_trace is None:
            self.storage.create_session(
                session_id=sid,
                workspace_dir=str(resolved_ws),
                question=question,
                preset=preset,
                pareto_bias=bias_val,
                status=SessionStatus.RUNNING,
            )
        elif existing_trace.status in {
            SessionStatus.PAUSED_QUORUM_FAILURE,
            SessionStatus.PAUSED_PARETO_APPROVAL,
            SessionStatus.PAUSED_STAGE1_APPROVAL,
            SessionStatus.PAUSED_BLUEPRINT_APPROVAL,
        }:
            self.storage.update_session_status(
                sid,
                status=SessionStatus.RUNNING,
                outcome_type=existing_trace.outcome_type,
                active_branch=existing_trace.active_branch,
                final_markdown=existing_trace.final_markdown,
                outcome=existing_trace.outcome,
            )
        self.storage.save_forge_run(forge)

        # ------------------------------------------------------------------
        # STAGE 1: 3-Vendor Blind Council (Carbon High + Astra Max + Opus High)
        # ------------------------------------------------------------------
        stage1_done = (
            existing_trace is not None
            and existing_trace.outcome is not None
            and existing_trace.status
            in {
                SessionStatus.CONVERGED_UNANIMOUS,
                SessionStatus.CONVERGED_ROUGH_CONSENSUS,
                SessionStatus.CONVERGED_PARETO_FORK,
                SessionStatus.MAX_ROUNDS_REACHED,
                SessionStatus.PAUSED_PARETO_APPROVAL,
                SessionStatus.PAUSED_STAGE1_APPROVAL,
                SessionStatus.PAUSED_BLUEPRINT_APPROVAL,
            }
        )

        if not stage1_done:
            forge.current_stage = PipelineStage.STAGE1_COUNCIL
            self.storage.save_forge_run(forge)
            await self._emit(
                CouncilEvent(
                    event_type="forge_stage_started",
                    session_id=sid,
                    round_num=1,
                    payload={"stage": PipelineStage.STAGE1_COUNCIL.value, "preset": preset},
                )
            )
            if resuming and existing_trace is not None:
                trace = await self.council_orchestrator.resume_session(
                    sid,
                    max_rounds=max_rounds,
                    random_seed=random_seed,
                    out_dir=out_dir,
                    war_room_template=war_room_template,
                )
            else:
                trace = await self.council_orchestrator.run_session(
                    question=question,
                    workspace_dir=resolved_ws,
                    preset=preset,
                    pareto_bias=bias_val,
                    max_rounds=max_rounds,
                    session_id=sid,
                    random_seed=random_seed,
                    out_dir=out_dir,
                    war_room_template=war_room_template,
                )

            if trace.status == SessionStatus.PAUSED_QUORUM_FAILURE:
                self.storage.save_forge_run(forge)
                self.storage.checkpoint_and_sync(
                    session_id=sid, out_dir=out_dir, war_room_template=war_room_template
                )
                reloaded = self.storage.load_session_trace(sid)
                assert reloaded is not None
                return reloaded

            if (
                trace.outcome_type == OutcomeType.PARETO_FORK
                and forge.pause_on_pareto
                and not resumed_from_stage1_pause
            ):
                forge.current_stage = PipelineStage.PAUSED_PARETO
                self.storage.save_forge_run(forge)
                self.storage.update_session_status(
                    sid,
                    status=SessionStatus.PAUSED_PARETO_APPROVAL,
                    outcome_type=trace.outcome_type,
                    active_branch=trace.active_branch,
                    final_markdown=trace.final_markdown,
                    outcome=trace.outcome,
                )
                self.storage.checkpoint_and_sync(
                    session_id=sid, out_dir=out_dir, war_room_template=war_room_template
                )
                await self._emit(
                    CouncilEvent(
                        event_type="forge_paused_pareto",
                        session_id=sid,
                        round_num=trace.outcome.rounds_completed if trace.outcome else 0,
                        payload={
                            "status": SessionStatus.PAUSED_PARETO_APPROVAL.value,
                            "active_branch": trace.active_branch,
                            "message": "Stage 1 出现帕累托双路线分歧，等待拍板选定路线后继续 Stage 2 编码。",
                        },
                    )
                )
                reloaded = self.storage.load_session_trace(sid)
                assert reloaded is not None
                return reloaded

            if forge.pause_after_stage1 and not resumed_from_stage1_pause:
                forge.current_stage = PipelineStage.PAUSED_STAGE1
                self.storage.save_forge_run(forge)
                self.storage.update_session_status(
                    sid,
                    status=SessionStatus.PAUSED_STAGE1_APPROVAL,
                    outcome_type=trace.outcome_type,
                    active_branch=trace.active_branch,
                    final_markdown=trace.final_markdown,
                    outcome=trace.outcome,
                )
                self.storage.checkpoint_and_sync(
                    session_id=sid, out_dir=out_dir, war_room_template=war_room_template
                )
                await self._emit(
                    CouncilEvent(
                        event_type="forge_paused_stage1",
                        session_id=sid,
                        round_num=trace.outcome.rounds_completed if trace.outcome else 0,
                        payload={
                            "status": SessionStatus.PAUSED_STAGE1_APPROVAL.value,
                            "outcome_type": trace.outcome_type.value if trace.outcome_type else None,
                            "active_branch": trace.active_branch,
                            "message": "Stage 1 架构盲审已收敛封板，等待人工审批方案后继续 Stage 2 施工图编译。",
                        },
                    )
                )
                reloaded = self.storage.load_session_trace(sid)
                assert reloaded is not None
                return reloaded
        else:
            assert existing_trace is not None
            trace = existing_trace

        # Restore coder remote_session_id if resuming mid-Stage 3/4
        if forge.coding_iterations and not self.coder_provider.remote_session_id:
            last_remote = forge.coding_iterations[-1].remote_session_id
            if last_remote:
                self.coder_provider.remote_session_id = last_remote

        heartbeat = self._make_heartbeat(sid)
        design_flaw_feedback = blueprint_feedback.strip()
        blueprint_redesigns = 0
        max_blueprint_redesigns = 1
        passed_qa = False

        while True:
            # --------------------------------------------------------------
            # STAGE 2: Implementation Blueprint Compiler (Gemini 4 Neon XHigh)
            # --------------------------------------------------------------
            need_new_blueprint = (not forge.blueprint_versions) or bool(design_flaw_feedback)
            if need_new_blueprint:
                forge.current_stage = PipelineStage.STAGE2_BLUEPRINT
                self.storage.save_forge_run(forge)
                await self._emit(
                    CouncilEvent(
                        event_type="forge_stage_started",
                        session_id=sid,
                        payload={
                            "stage": PipelineStage.STAGE2_BLUEPRINT.value,
                            "model": self.architect_provider.seat.model_id,
                            "effort": self.architect_provider.seat.effort,
                        },
                    )
                )
                bp_prompt = _build_stage2_blueprint_prompt(
                    question=trace.question,
                    trace=trace,
                    design_flaw_feedback=design_flaw_feedback,
                )
                blueprint, _ = await self.architect_provider.compile_blueprint(
                    bp_prompt,
                    resolved_ws,
                    heartbeat=heartbeat,
                )
                self._upsert_pipeline_actor_usage(
                    session_id=sid,
                    seat_id="forge_architect",
                    display_name=f"{self.architect_provider.seat.display_name} ({self.architect_provider.seat.effort})",
                    cli_type=self.architect_provider.seat.channel.value,
                    model_id=self.architect_provider.seat.model_id,
                    role_title="Stage 2 施工图强契约编译官",
                    remote_session_id=self.architect_provider.remote_session_id,
                    usage=self.architect_provider.usage,
                )
                forge.blueprint_versions.append(blueprint)
                design_flaw_feedback = ""
                self.storage.save_forge_run(forge)
                self.storage.checkpoint_and_sync(
                    session_id=sid, out_dir=out_dir, war_room_template=war_room_template
                )
                await self._emit(
                    CouncilEvent(
                        event_type="blueprint_compiled",
                        session_id=sid,
                        payload={
                            "version_num": len(forge.blueprint_versions),
                            "blueprint": blueprint.model_dump(mode="json"),
                        },
                    )
                )

                if effective_pause_blueprint and blueprint_redesigns == 0:
                    forge.current_stage = PipelineStage.PAUSED_BLUEPRINT
                    self.storage.save_forge_run(forge)
                    self.storage.update_session_status(
                        sid,
                        status=SessionStatus.PAUSED_BLUEPRINT_APPROVAL,
                        outcome_type=trace.outcome_type,
                        active_branch=trace.active_branch,
                        final_markdown=trace.final_markdown,
                        outcome=trace.outcome,
                    )
                    self.storage.checkpoint_and_sync(
                        session_id=sid, out_dir=out_dir, war_room_template=war_room_template
                    )
                    await self._emit(
                        CouncilEvent(
                            event_type="forge_paused_blueprint",
                            session_id=sid,
                            round_num=len(forge.blueprint_versions),
                            payload={
                                "status": SessionStatus.PAUSED_BLUEPRINT_APPROVAL.value,
                                "version_num": len(forge.blueprint_versions),
                                "blueprint_title": blueprint.blueprint_title,
                                "target_files_count": len(blueprint.target_files),
                                "message": "Stage 2 文件级施工蓝图已编译完成，等待人工审批后进入 Stage 3 沙箱编码。",
                            },
                        )
                    )
                    reloaded = self.storage.load_session_trace(sid)
                    assert reloaded is not None
                    return reloaded

            # --------------------------------------------------------------
            # Prepare persistent isolated Git worktree for Stages 3 & 4
            # --------------------------------------------------------------
            worktree_dir, branch_name, _ = await prepare_forge_worktree(
                resolved_ws,
                sid,
                worktree_root=self.worktree_root,
            )
            forge.worktree_dir = str(worktree_dir)
            forge.branch_name = branch_name
            self.storage.save_forge_run(forge)

            active_blueprint = forge.blueprint_versions[-1]
            bp_ver = len(forge.blueprint_versions)

            # --------------------------------------------------------------
            # STAGE 3 <-> STAGE 4 Closed-Loop Coding & Adversarial QA
            # --------------------------------------------------------------
            request_redesign = False
            last_qa_failure: QAIterationRecord | None = (
                forge.qa_iterations[-1]
                if (
                    forge.qa_iterations
                    and forge.qa_iterations[-1].verdict.verdict == QAVerdictType.FAIL_IMPLEMENTATION_BUG
                )
                else None
            )

            for _loop_idx in range(forge.max_fix_loops):
                next_code_iter = len(forge.coding_iterations) + 1
                forge.current_stage = PipelineStage.STAGE3_CODING
                self.storage.save_forge_run(forge)
                await self._emit(
                    CouncilEvent(
                        event_type="forge_stage_started",
                        session_id=sid,
                        round_num=next_code_iter,
                        payload={
                            "stage": PipelineStage.STAGE3_CODING.value,
                            "iteration_num": next_code_iter,
                            "coder_model": self.coder_provider.coder_model,
                            "coder_effort": self.coder_provider.coder_effort,
                        },
                    )
                )
                await self._emit(
                    CouncilEvent(
                        event_type="coding_iteration_started",
                        session_id=sid,
                        round_num=next_code_iter,
                        seat_id="deepseek_coder",
                        payload={
                            "iteration_num": next_code_iter,
                            "blueprint_version": bp_ver,
                            "coder_model": self.coder_provider.coder_model,
                        },
                    )
                )

                coding_prompt = _build_stage3_coding_prompt(
                    question=trace.question,
                    blueprint=active_blueprint,
                    worktree_dir=worktree_dir,
                    iteration_num=next_code_iter,
                    qa_failure_feedback=last_qa_failure,
                )
                coder_turn = await self.coder_provider.run_coding_turn(
                    coding_prompt,
                    worktree_dir,
                    heartbeat=heartbeat,
                    use_remote_session=(last_qa_failure is not None),
                )
                changed_files, diff_text = await capture_worktree_diff(worktree_dir)
                static_ok, static_out = await run_worktree_static_checks(
                    worktree_dir,
                    changed_files,
                    commands=active_blueprint.static_check_commands,
                )

                coding_rec = CodingIterationRecord(
                    session_id=sid,
                    iteration_num=next_code_iter,
                    blueprint_version=bp_ver,
                    coder_model=self.coder_provider.coder_model,
                    coder_effort=self.coder_provider.coder_effort,
                    route_name=coder_turn.route_name,
                    base_url=coder_turn.base_url,
                    remote_session_id=coder_turn.session_id,
                    worktree_dir=str(worktree_dir),
                    branch_name=branch_name,
                    changed_files=changed_files,
                    diff_text=diff_text,
                    coder_summary=coder_turn.summary_text,
                    static_check_passed=static_ok,
                    static_check_output=static_out,
                    elapsed_sec=coder_turn.elapsed_sec,
                    usage=coder_turn.usage,
                )
                forge.coding_iterations.append(coding_rec)
                forge.final_diff = diff_text
                self._upsert_pipeline_actor_usage(
                    session_id=sid,
                    seat_id="deepseek_coder",
                    display_name=f"DeepSeek ({self.coder_provider.coder_model} · {self.coder_provider.coder_effort})",
                    cli_type=ChannelType.CLAUDE_CODE.value,
                    model_id=self.coder_provider.coder_model,
                    role_title="Stage 3 隔离工作树高吞吐编码手",
                    remote_session_id=self.coder_provider.remote_session_id,
                    usage=self.coder_provider.usage,
                )
                self.storage.save_forge_run(forge)
                self.storage.checkpoint_and_sync()
                await self._emit(
                    CouncilEvent(
                        event_type="coding_iteration_completed",
                        session_id=sid,
                        round_num=next_code_iter,
                        seat_id="deepseek_coder",
                        payload={
                            "iteration_num": next_code_iter,
                            "route_name": coder_turn.route_name,
                            "changed_files": changed_files,
                            "static_check_passed": static_ok,
                            "record": coding_rec.model_dump(mode="json"),
                        },
                    )
                )

                # ----------------------------------------------------------
                # STAGE 4: Adversarial QA & Immutability Verification Gate
                # ----------------------------------------------------------
                next_qa_iter = len(forge.qa_iterations) + 1
                forge.current_stage = PipelineStage.STAGE4_QA
                self.storage.save_forge_run(forge)
                await self._emit(
                    CouncilEvent(
                        event_type="forge_stage_started",
                        session_id=sid,
                        round_num=next_qa_iter,
                        payload={
                            "stage": PipelineStage.STAGE4_QA.value,
                            "iteration_num": next_qa_iter,
                            "qa_model": self.qa_provider.seat.model_id,
                            "qa_effort": self.qa_provider.seat.effort,
                        },
                    )
                )
                await self._emit(
                    CouncilEvent(
                        event_type="qa_iteration_started",
                        session_id=sid,
                        round_num=next_qa_iter,
                        seat_id="forge_qa",
                        payload={
                            "iteration_num": next_qa_iter,
                            "qa_model": self.qa_provider.seat.model_id,
                            "qa_effort": self.qa_provider.seat.effort,
                        },
                    )
                )

                # Guardrail 1: Pre-QA SHA-256 byte snapshot of all non-test files!
                protected_snapshot = snapshot_protected_files(worktree_dir)

                qa_prompt = _build_stage4_qa_prompt(
                    question=trace.question,
                    trace=trace,
                    blueprint=active_blueprint,
                    coding_record=coding_rec,
                    worktree_dir=worktree_dir,
                    iteration_num=next_qa_iter,
                )
                qa_t0 = time.monotonic()
                qa_verdict, qa_turn_usage = await self.qa_provider.run_adversarial_qa(
                    qa_prompt,
                    worktree_dir,
                    heartbeat=heartbeat,
                    use_remote_session=(next_qa_iter > 1),
                )
                qa_elapsed = round(time.monotonic() - qa_t0, 3)

                # Guardrail 1 verification: revert any unauthorized edits to protected src/ files!
                tampered_files = verify_and_revert_tampered_files(worktree_dir, protected_snapshot)
                src_tamper_detected = len(tampered_files) > 0
                if src_tamper_detected:
                    await self._emit(
                        CouncilEvent(
                            event_type="qa_tamper_reverted",
                            session_id=sid,
                            round_num=next_qa_iter,
                            seat_id="forge_qa",
                            payload={
                                "iteration_num": next_qa_iter,
                                "tampered_files_reverted": tampered_files,
                            },
                        )
                    )
                    if qa_verdict.verdict == QAVerdictType.PASS:
                        qa_verdict = qa_verdict.model_copy(
                            update={
                                "verdict": QAVerdictType.FAIL_IMPLEMENTATION_BUG,
                                "all_tests_passed": False,
                                "defect_details": [
                                    *qa_verdict.defect_details,
                                    f"测改分离锁拦截：QA 测试官私自修改了受保护业务文件 ({', '.join(tampered_files)})，已自动回滚还原。",
                                ],
                                "fix_instructions": (
                                    qa_verdict.fix_instructions
                                    or f"请由编码器在业务文件 {', '.join(tampered_files)} 中正式完成修复以通过测试。"
                                ),
                            }
                        )

                # Guardrail 2 verification: AST anti-fake-green check on newly added test files
                mock_cheat_flags = audit_added_tests_for_fake_green(
                    worktree_dir,
                    qa_verdict.added_test_files,
                )
                if mock_cheat_flags and qa_verdict.verdict == QAVerdictType.PASS:
                    # Downgrade hollow `assert True` / `except: pass` fake-green verdicts
                    has_hard_cheat = any(
                        ":trivial_assert_true" in fl or ":swallowed_exception_pass" in fl
                        for fl in mock_cheat_flags
                    )
                    if has_hard_cheat:
                        qa_verdict = qa_verdict.model_copy(
                            update={
                                "verdict": QAVerdictType.FAIL_IMPLEMENTATION_BUG,
                                "all_tests_passed": False,
                                "defect_details": [
                                    *qa_verdict.defect_details,
                                    f"反假测静态审计未通过：发现空洞断言或吞异常假测试 ({', '.join(mock_cheat_flags)})。",
                                ],
                            }
                        )

                qa_rec = QAIterationRecord(
                    session_id=sid,
                    iteration_num=next_qa_iter,
                    qa_model=self.qa_provider.seat.model_id,
                    qa_effort=self.qa_provider.seat.effort,
                    verdict=qa_verdict,
                    src_tamper_detected=src_tamper_detected,
                    tampered_files_reverted=tampered_files,
                    mock_cheat_flags=mock_cheat_flags,
                    elapsed_sec=qa_elapsed,
                    usage=qa_turn_usage,
                )
                forge.qa_iterations.append(qa_rec)

                # Refresh final_diff so verified adversarial tests in `tests/` are included too!
                _, updated_diff = await capture_worktree_diff(worktree_dir)
                forge.final_diff = updated_diff

                self._upsert_pipeline_actor_usage(
                    session_id=sid,
                    seat_id="forge_qa",
                    display_name=f"{self.qa_provider.seat.display_name} (QA · {self.qa_provider.seat.effort})",
                    cli_type=self.qa_provider.seat.channel.value,
                    model_id=self.qa_provider.seat.model_id,
                    role_title="Stage 4 测改分离对抗验收官",
                    remote_session_id=self.qa_provider.remote_session_id,
                    usage=self.qa_provider.usage,
                )
                self.storage.save_forge_run(forge)
                self.storage.checkpoint_and_sync()

                await self._emit(
                    CouncilEvent(
                        event_type="qa_verdict_submitted",
                        session_id=sid,
                        round_num=next_qa_iter,
                        seat_id="forge_qa",
                        payload={
                            "iteration_num": next_qa_iter,
                            "verdict": qa_verdict.verdict.value,
                            "all_tests_passed": qa_verdict.all_tests_passed,
                            "src_tamper_detected": src_tamper_detected,
                            "record": qa_rec.model_dump(mode="json"),
                        },
                    )
                )

                if qa_verdict.verdict == QAVerdictType.PASS:
                    passed_qa = True
                    break

                if (
                    qa_verdict.verdict == QAVerdictType.FAIL_DESIGN_FLAW
                    and blueprint_redesigns < max_blueprint_redesigns
                ):
                    blueprint_redesigns += 1
                    design_flaw_feedback = (
                        f"QA 实测发现接口契约设计缺陷：{qa_verdict.summary}\n"
                        + "\n".join(f"- {d}" for d in qa_verdict.defect_details)
                        + (f"\n修复建议：{qa_verdict.fix_instructions}" if qa_verdict.fix_instructions else "")
                    )
                    # Reset coder session for redesigned blueprint
                    self.coder_provider.remote_session_id = None
                    request_redesign = True
                    break

                last_qa_failure = qa_rec

            if passed_qa or not request_redesign:
                break

        # ------------------------------------------------------------------
        # Finalize Forge Pipeline Status & Atomic Bundle Export
        # ------------------------------------------------------------------
        if passed_qa:
            forge.current_stage = PipelineStage.COMPLETED
            terminal_status = SessionStatus.FORGE_COMPLETED
        else:
            forge.current_stage = PipelineStage.FAILED
            terminal_status = SessionStatus.FAILED

        self.storage.save_forge_run(forge)
        latest_trace = self.storage.load_session_trace(sid)
        self.storage.update_session_status(
            sid,
            status=terminal_status,
            outcome_type=latest_trace.outcome_type if latest_trace else None,
            active_branch=latest_trace.active_branch if latest_trace else "main",
            final_markdown=latest_trace.final_markdown if latest_trace else "",
            outcome=latest_trace.outcome if latest_trace else None,
        )
        self.storage.checkpoint_and_sync(
            session_id=sid,
            out_dir=out_dir,
            war_room_template=war_room_template,
        )

        rounds_done = (
            latest_trace.outcome.rounds_completed
            if (latest_trace and latest_trace.outcome)
            else 0
        )
        await self._emit(
            CouncilEvent(
                event_type="forge_completed",
                session_id=sid,
                round_num=rounds_done,
                payload={
                    "status": terminal_status.value,
                    "forge_stage": forge.current_stage.value,
                    "coding_iterations": len(forge.coding_iterations),
                    "qa_iterations": len(forge.qa_iterations),
                    "branch_name": forge.branch_name,
                    "worktree_dir": forge.worktree_dir,
                },
            )
        )
        await self._emit(
            CouncilEvent(
                event_type="session_completed",
                session_id=sid,
                round_num=rounds_done,
                payload={
                    "status": terminal_status.value,
                    "outcome_type": (
                        latest_trace.outcome_type.value
                        if (latest_trace and latest_trace.outcome_type)
                        else None
                    ),
                    "active_branch": latest_trace.active_branch if latest_trace else "main",
                    "rounds_completed": rounds_done,
                    "forge_stage": forge.current_stage.value,
                },
            )
        )

        final_trace = self.storage.load_session_trace(sid)
        assert final_trace is not None
        return final_trace
