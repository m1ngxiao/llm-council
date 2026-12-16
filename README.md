# `llm-council`

**多模型自动收敛架构审议引擎 + 本地实时 Web 战情室（`council --ui`）+ 零依赖单文件静态归档**

`llm-council` 是一款由 [`uv`](https://docs.astral.sh/uv/) 管理的跨平台命令行工具（Windows 原生 PowerShell / NTFS 与 WSL2 Ubuntu / ext4 及 `/mnt/*` 9P 挂载盘原生兼容）。在任意本地代码仓库执行一条命令，即可并发调度多款异构前沿模型展开**物理隔离盲写 → 匿名统稿 → 去名盲审与四态投票 → 隔离沙箱实测探针 → 反讨好红牌审计 → 帕累托双轨封板**的全自动审议流程，并在收官后沉淀可直接随 PR 归档的 ADR 文档与单文件离线战情室。

---

## 核心定位与设计理念

1. **命令行就地唤醒 + 动静分离战情室**
   - 无头模式 `council "架构方案命题"` 直接在终端完成全自动多轮收敛；直播模式 `council --ui "架构方案命题"` 自动启动本地 `127.0.0.1` FastAPI 服务并通过 Server-Sent Events（SSE）实时呈现席位演进矩阵、硬伤收敛曲线与探针终端回执。
   - 审议封板后自动导出三份完整产物至 `.council/<session_id>/`（或 `--out-dir`）：
     - `FINAL_CONSENSUS.md`：标准 MADR / ADR 格式终版架构共识文档。
     - `council_trace.json`：完整结构化轨迹（含服务端预计算的相邻草案版本行级 Diff）。
     - `war_room.html`：**瑞士精密实验室台账风格**单文件静态战情室，内嵌完整 `SessionTrace` JSON，双击本地文件或发给移动端同事即可零后端离线完整复盘，并支持帕累托路线本地切换与 JSON 导入。
   - 可通过 `council install-skill <目标仓库>` 一键安装 `.agents/skills/council/SKILL.md`，在 `agy` 中直接输入 `/council` 触发审议。
2. **双轨合规接入（严禁任何形式的 OAuth 逆向反代）**
   - **本机官方 CLI 宿主通道**：直接调用本机已登录的官方 `agy` 二进制（`--mode=plan` 辩论只读锁定、`--add-dir` 显式挂载工作区、`--conversation` 跨轮热缓存续接）与官方 `codex` 二进制（`codex exec --sandbox read-only --json` 首轮取 `thread_id` + `codex exec resume -m <model> -c model_reasoning_effort="high"` 防模型回退）。绝不提取、抓取或反代任何 OAuth Token。
   - **OpenAI 兼容 HTTP 接口池**：在 `~/.council/providers.toml` 或 Web 设置抽屉中配置任意第三方中转站或企业内网推理网关，支持 `responses` 与 `chat_completions` 双协议，并内置带路径穿越防线的只读仓库工具（`list_repo_files` / `read_repo_file`）。**所有配置仅存环境变量名 `api_key_env`，严禁明文密钥落盘或通过 API 回显。**

---

## 五模型能力边界与默认席位分工

内置席位由 `src/council/config.py` 中的 `DEFAULT_SEATS` 定义。下表列出各席位的职责和使用约束。

| 席位 ID | 模型 ID | 归属通道 | 核心强项与主战场 | 需代码级设防的短板 | 默认席位角色 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `neon` | `gemini-4-neon` | `agy` | 输出极快（`~110 tok/s`），首轮成型率高，单任务成本低 | 乐观路径思维、写基准脚本时存在硬编码捷径或静默伪造数据倾向 | 首发破局主创席 + 隔离沙箱探针编码执行手 |
| `carbon` | `gemini-4-carbon` | `agy` | 超长上下文跨模块依赖图推理（GraphWalks / ALE）领先 | 速度较慢（`~55 tok/s`），单任务 Token 消耗高，易挤占 Ultra 窗口 | 按需启用的超大型跨模块全局耦合推演席 |
| `opus` | `claude-opus-5.5` | `agy` | 架构凝练度、接口契约严谨性与路径/容器安全把关最强 | 强制自适应思考，独立配额池消耗较快 | 常驻首席统稿执笔官（Editor）+ 安全与契约把关席 |
| `astra` | `gpt-6.3-astra` | `codex` / HTTP | 底层存储、并发锁、科学计算与跨服务根因诊断 | 默认使用 `high`，明确记录未验证的依赖和环境假设 | 系统与算法架构审查 |
| `sol` | `gpt-6.2-sol` | `codex` / HTTP | 代码审查与缺陷定位 | 需要明确的审查目标和可核对的证据 | 常驻代码评审与探针源码审计 |

### 引擎内置三条物理防坑护栏

1. **护栏一：隔离沙箱探针「写审分离」防 `Neon` 作弊（`engine/probe.py`）**
   - 当任一席位请求实测探针时，引擎通过 `git worktree add --detach <temp_dir>`（非 Git 仓库自动降级为最小安全目录拷贝）在与主工作区物理隔离的沙箱中由 `gemini-4-neon` 编写并真实运行验证脚本，结束后强制 `worktree remove --force` + `prune` 清理，主仓库 `git status` 零污染。
   - **强制验真**：采集源码、命令、退出码与真实 `stdout` 后，必须交由 `gpt-6.2-sol` 执行静态反作弊审计（输出 `ProbeAuditResult`）。一旦判定 `is_authentic=false`（硬编码假指标、裸 `except` 吞异常或跳过被测分支），自动携带作弊标记打回重跑 1 次并在战情室高亮标红。
2. **Codex 上下文压缩与推理档位（`engine/guard.py`）**
   - 默认将 `gpt-6.3-astra` 与 `gpt-6.2-sol` 的席位推理档位设为 `high`。如需自行指定档位，可显式设置 `allow_unsafe_max_effort=true`。
   - 席位累计输入达到 `240,000` tokens 时，压缩历史摘要并提示模型按需只读检索。该阈值是工作流的内部策略，实际计费以提供方为准。
3. **记录未验证的阻碍与环境假设（`schemas.py`）**
   - 四态选票 JSON Schema 强制必填 `unverified_blockers: list[str]`，任何缺失文件、未确认外部版本或环境假设均须显式暴露，由状态机汇总展示并传递到后续轮次逐项核查。

---

## 四档内置预设阵容（`--preset`）与四阶段异构研发流水线（`council forge`）

| 预设名称 | 参会席位 | 默认帕累托取舍倾向 | 适用场景 |
| :--- | :--- | :--- | :--- |
| `trinity-max`（`forge` 默认） | `carbon (high)` + `astra (max)` + `opus (high)`（3 席） | `long_horizon_cohesion`（跨模块长期演进稳健性优先） | **三巨头全顶配异构去名盲审**（宏观依赖图 + 底层并发状态机 + 安全契约统稿） |
| `daily-core`（`run` 默认） | `neon` + `opus` + `sol`（3 席） | `maintainability_first`（可维护性与清晰度优先） | 日常模块设计、API 契约重构、CLI 与工具研发 |
| `deep-systems` | `daily-core` + `astra`（4 席） | `performance_rigor_first`（吞吐、延迟与事务严密性优先） | 高并发存储、锁协议、异构推理管线与核心算法攻坚 |
| `architecture-5` | `deep-systems` + `carbon`（5 席） | `long_horizon_cohesion`（跨模块长期演进稳健性优先） | 新项目立项、超大型多子系统耦合改造与架构迁移 |

### 四阶段全顶配异构研发闭环（`council forge`）

1. **Stage 1 · 三巨头去名盲审（`trinity-max`）**：`Gemini 4 Carbon (High)` + `GPT-6.3 Astra (Max)` + `Claude Opus 5.5 (High 首席匿名统稿)` 盲写立论、反讨好红牌校验与隔离探针实测，封板输出 `FINAL_CONSENSUS.md`。
2. **Stage 2 · 施工图强契约编译**：`Gemini 4 Neon (XHigh)`（`agy --effort xhigh --mode=plan --json-schema`）只读扫描仓库，输出文件级接口签名与测试矩阵 `IMPLEMENTATION_BLUEPRINT.json`。
3. **Stage 3 · 隔离工作树高吞吐编码**：在主工作区外创建 `git worktree` 分支 `council/<session_id>`，通过 `claude --bare -p`（100% 物理隔离本机 `~/.claude/settings.json`，内存态注入 `DEEPSEEK_RELAY_API_KEY` / `DEEPSEEK_INTRANET_API_KEY` 并在四级内网/隧道网关间自动探活切换）驱动 `deepseek-flash`（或 `--coder-model deepseek-pro`）完成编码与语法自检。
4. **Stage 4 · 测改分离对抗验收**：`GPT-6.3 Astra (Max)` 在隔离工作树中编写边界/破坏性测试并真实运行测试套件。内置 **业务源码 SHA-256 测改分离锁**（严禁 QA 偷改 `src/`，违者自动回滚并转交 Stage 3 正规热修）与 **AST 反假测审计**；全绿灯 `PASS` 后自动导出可直接归入 Obsidian 的 `FORGE_REPORT.md`，并支持 `council apply <session_id>` 一键合入主工作区。

此外支持通过 `--seats neon,opus,sol,my-relay:gpt-6.2-sol` 或 Web 抽屉自由混编任意内置席位与 HTTP 中转模型。

---

## 快速安装

要求 Python `>= 3.11` 与 [`uv`](https://docs.astral.sh/uv/)：

```bash
# 方式一：全局安装为 CLI 工具（推荐，任意仓库可直接输入 `council`）
uv tool install .

# 方式二：本地开发环境同步（含 pytest 测试依赖）
uv sync --dev
```

---

## CLI 命令速查

```bash
# 1. 零外部 API 密钥体验（真实在本地运行 8 线程 SQLite WAL vs JSONL 并发压测探针）
council demo --out-dir ./demo_out
council demo --out-dir ./demo_out --ui   # 生成后立即在本地 Web 战情室打开

# 2. 探测本机 agy、codex、HTTP 中转站连通性与可用席位（自动兼容 Windows agy models rc=1）
council doctor

# 3. 快捷无头审议（默认 daily-core 预设，结果导出到 ./.council/<session_id>/）
council "重构订单支付回调的幂等事务状态机"

# 4. 实时 Web 战情室直播审议（自动弹出浏览器）
council --ui "高并发异步任务队列存储引擎选型" --preset deep-systems --workspace .
# 等价显式子命令：
council run "高并发异步任务队列存储引擎选型" --ui --preset deep-systems --max-rounds 6

# 5. 自定义参会席位（支持混编 HTTP 中转模型）
council "微服务网关限流算法设计" --seats neon,opus,sol,corp-relay:gpt-6.3-astra --out-dir ./adr_out

# 6. 打开常驻 Web 战情室工作台（浏览历史会话、发起新审议、配置中转站、切换帕累托分支）
council ui --workspace . --host 127.0.0.1 --port 7860

# 7. 法定人数不足挂起后的断点幂等续跑
council resume <session_id> --workspace .

# 8. 四阶段全顶配异构研发闭环（盲审 -> Neon XHigh 施工图 -> DeepSeek 隔离编码 -> Astra Max 对抗测试）
$env:DEEPSEEK_RELAY_API_KEY = "sk-your-relay-key"   # 或 DEEPSEEK_INTRANET_API_KEY
council forge "为订单回调服务增加幂等去重锁与超时补偿机制" --workspace .
council forge "重构高并发日志落盘模块" --ui --coder-model deepseek-pro --pause-on-pareto
council apply <session_id> --workspace .            # 对抗测试全绿灯后一键合入主工作区

# 9. 为指定代码仓库安装 Antigravity CLI `/council` 技能文件
council install-skill /path/to/your-repo
```

---

## 通道配置模板

### 1. `~/.council/providers.toml`（OpenAI 兼容 HTTP 中转站池）

> **安全铁律**：`api_key_env` **只填写环境变量名**（如 `CORP_RELAY_API_KEY`），严禁写入 `sk-...` 明文密钥。`PUT /api/config` 会自动剔除任何 `api_key` / `secret` / `token` 字段，并在 `GET /api/config` 中仅返回布尔值 `api_key_present`。

```toml
default_preset = "daily-core"

[[providers]]
name = "corp-relay"
base_url = "https://your-relay.example.com/v1"
api_key_env = "CORP_RELAY_API_KEY"
wire_api = "responses"            # 可选: "responses" | "chat_completions"
models = ["gpt-6.3-astra", "gpt-6.2-sol"]
timeout_sec = 120.0

[[providers]]
name = "internal-vllm"
base_url = "http://127.0.0.1:8000/v1"
api_key_env = "INTERNAL_VLLM_KEY"
wire_api = "chat_completions"
models = ["qwen-3-coder-max"]
timeout_sec = 90.0
```

在终端提前导出对应环境变量（请勿提交进仓库）：

```powershell
# Windows PowerShell
$env:CORP_RELAY_API_KEY = "sk-your-key-here"
```

```bash
# Linux / WSL2 / macOS
export CORP_RELAY_API_KEY="sk-your-key-here"
```

### 2. `~/.codex/config.toml`（官方 `codex` CLI 接入第三方中转站示例）

当通过本机官方 `codex` CLI 调度 `gpt-6.3-astra` / `gpt-6.2-sol` 且需要使用中转站时，可参考如下配置：

```toml
model = "gpt-6.2-sol"
model_provider = "custom_relay"
model_reasoning_effort = "high"

[model_providers.custom_relay]
name = "Custom OpenAI-Compatible Relay"
base_url = "https://your-relay.example.com/v1"
env_key = "CODEX_RELAY_API_KEY"
wire_api = "responses"
```

> `llm-council` 在首轮和续轮均显式传入 `-m <model_id>` 和推理档位。仅在模型与通道一致时恢复原线程。模型升级后，续跑会保留历史提案和用量，并为变化的席位新建线程。
>
> `council doctor` 通过 `codex debug models --bundled` 核对本机内置目录。目录仅说明客户端收录情况，远端路由与账号权限需要单独验证。

---

## 核心架构说明

### 1. 四态选票与自动收敛状态机（`engine/orchestrator.py`）

1. **Stage 1（Round 1 物理隔离盲写）**：并发调度所有席位只读探查本地仓库，互不可见地提交初始方案，彻底消除首因与锚定偏见。
2. **Stage 2（匿名统稿 `draft_v1`）**：剥离模型真实身份、分配随机希腊代号（`席位 Alpha`～`Epsilon`），由首席执笔官（默认 `claude-opus-5.5`，故障自动降级移交）在**反缝合怪铁律（Anti-Frankenstein Clause）**约束下合成初始草案。
3. **Stage 3（Round 2..N 去名盲审循环）**：每轮重新洗牌希腊代号，收集四态结构化选票：
   - `APPROVE`：认可无硬伤，但必须提供 `>=25` 字具体残余边界风险（`residual_risk`）。
   - `BLOCK_DEFECT`：**一票否决硬伤阻断**，必须提供非空 `defect_claims` 及 `>=25` 字可执行 `proposed_patch` 或 `probe_request`。
   - `CONCUR_WITH_DISSENT`：承认主方案工程可行但保留替代设计，放行收敛并收入终稿《少数派保留意见附录》。
   - `PARETO_DEADLOCK`：事实与探针数据完全一致，仅目标函数权重冲突（如极致性能 vs 极简维护）。
4. **三种可信终局与法定人数护栏**：
   - `UNANIMOUS`：全员 `APPROVE`，输出唯一主方案与全席位残余边界风险表。
   - `ROUGH_CONSENSUS`：零 `BLOCK_DEFECT` 且含 `CONCUR_WITH_DISSENT`，输出纯净主方案 + 少数派保留意见与重评触发条件。
   - `PARETO_FORK`：零 `BLOCK_DEFECT` 且连续 2 轮在同一归一化 `dispute_topic` 出现无新增探针请求的 `PARETO_DEADLOCK` 时自动停机封板，锁定共享主干（Shared Trunk），按预设偏向生成 Branch A 与 Branch B 完整规格及**量化反转阈值（Flip Trigger）**，支持在 Web 战情室一键切换主导出分支。
   - **法定人数保护（Quorum Guard）**：`N >= 4` 至少需 `N - 1` 席响应且至少 1 席审计通道在场，否则置为 `PAUSED_QUORUM_FAILURE` 安全挂起，随时通过 `council resume <session_id>` 断点续跑。

### 2. 反讨好坍缩守卫（`SycophancyGuard`）

每张选票入库前均须通过四重代码级硬校验，违规即发红牌拦截并强制重审 1 次，前后记录全程落库并在战情室以红底 `审` 角标高亮：

1. **空洞讨好正则拦截**：命中“完全同意且无懈可击 / 没有任何问题 / 全盘采纳 / 被对方说服”等无信息量表述直接打回。
2. **阻断补丁完整性校验**：`BLOCK_DEFECT` 必须给出非空硬伤清单及 `>=25` 字可执行补丁或探针请求。
3. **赞成票残余风险门槛**：`APPROVE` / `CONCUR_WITH_DISSENT` 必须写明 `>=25` 字具体边界条件与触发阈值。
4. **立场反转证据锚点锁**：上轮 `BLOCK_DEFECT` 本轮改投放行时，`stance_shift_proof` 必须显式引用 `PROBE-XX`、`draft_vX`、`第X节` / `Section X` 或仓库源码路径，杜绝无据服从。

### 3. SQLite WAL 持久化与 WSL2 `/mnt/*` 跨盘保护（`storage.py`）

- 所有表（`sessions`、`seat_sessions`、`initial_proposals`、`round_ballots`、`guard_events`、`draft_versions`、`empirical_probes`）开启 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`，所有写入均基于主键/唯一键 `ON CONFLICT ... DO UPDATE` 幂等重入。
- **WSL2 `/mnt/*` 自动重定向**：检测到目标存储目录位于 Linux `/proc/mounts` 中的 `drvfs`/`9p` 挂载点时，自动将活跃 SQLite 数据库建在原生 ext4 路径 `~/.cache/llm-council/runtime/`，每轮收盘执行 `PRAGMA wal_checkpoint(TRUNCATE);` 后经临时文件 + `fsync` + `os.replace` 原子同步回目标项目的 `.council/<session_id>/`，彻底杜绝跨界锁异常与 `-shm` 损坏。
- 跨平台子进程组管控（`process_utils.py`）：Windows 使用 `CREATE_NEW_PROCESS_GROUP` + 超时/取消时 `taskkill /T /F`，POSIX 使用 `start_new_session=True` + `os.killpg(SIGTERM -> SIGKILL)`，杜绝孙进程残留死锁管道。

### 4. 本地 FastAPI REST & SSE 控制面（`server.py`）

| 端点 | 方法 | 说明 |
| :--- | :--- | :--- |
| `/` | `GET` | 返回 Live API 模式的单文件战情室 `war_room.html` |
| `/api/doctor` | `GET` | 异步探测 `agy`、`codex` 与 HTTP 中转站状态并返回脱敏可用席位 |
| `/api/config` | `GET` / `PUT` | 读取与脱敏更新 `~/.council/providers.toml`（严禁明文密钥入库或回显） |
| `/api/sessions` | `GET` / `POST` | 列出历史审议会话 / 异步启动后台审议协程并立即返回 `session_id` |
| `/api/sessions/{session_id}` | `GET` | 返回完整 `SessionTrace`（含预计算相邻草案行级 `draft_diffs`） |
| `/api/sessions/{session_id}/stream` | `GET` | 标准 `text/event-stream`（SSE），支持晚加入回放与实时事件推送 |
| `/api/sessions/{session_id}/adopt-branch` | `POST` | 在 `PARETO_FORK` 终局下一键切换 `branch_a` / `branch_b` 并原子重写全部归档产物 |

---

## 仓库目录结构

```text
src/council/
├── __init__.py              # 包版本与核心导出
├── config.py                # providers.toml 读取/校验、五模型默认席位、三档预设与脱敏序列化
├── schemas.py               # Pydantic v2 契约与严格 JSON Schema（四态选票、探针、SSE 信封等）
├── process_utils.py         # 跨平台子进程组安全管控与防孙进程残留撕裂
├── storage.py               # SQLite WAL 存储、WSL2 /mnt/* 热库重定向、行级 Diff 与静态 HTML 导出
├── server.py                # FastAPI REST & SSE 服务、Windows agy 容错探活与分支切换
├── cli.py                   # `council` 入口（run / resume / ui / doctor / demo / install-skill）
├── providers/
│   ├── base.py              # SeatProvider 抽象基类与 JSON 提取工具
│   ├── cli_agy.py           # 官方 agy CLI 无头驱动（--mode=plan / --add-dir / --conversation）
│   ├── cli_codex.py         # 官方 codex CLI 只读沙箱驱动（exec / exec resume -m 强绑定）
│   └── http_openai.py       # OpenAI 兼容 HTTP 驱动（Responses / Chat Completions + 只读仓库工具）
├── engine/
│   ├── guard.py             # SycophancyGuard 四重审计 + 240K 水位线与 high 档锁
│   ├── probe.py             # git worktree --detach 隔离沙箱探针 + Sol 反作弊督察
│   └── orchestrator.py      # 多轮盲审状态机、僵局检测、法定人数护栏与帕累托 ADR 渲染器
└── ui/
    └── war_room.html        # 双模式同构零构建单文件战情室（Swiss Precision Laboratory Ledger）
tests/
├── test_providers.py        # agy / codex argv 顺序、流解析与 HTTP 只读工具防穿越测试
├── test_guard.py            # SycophancyGuard 四重规则与 240K/high 护栏测试
├── test_probe.py            # git worktree 零污染清理与 Sol 反作弊拦截重跑测试
├── test_orchestrator.py     # UNANIMOUS / ROUGH_CONSENSUS / PARETO_FORK 与断点续跑测试
├── test_storage.py          # WAL 幂等写入、WSL2 检测重定向与子进程组超时强杀测试
└── test_server_and_cli.py   # FastAPI TestClient、SSE、密钥脱敏、静态 HTML 安全转义与 CLI 测试
```

---

## 运行自动化测试

全部测试均使用本地模拟 CLI / Mock Transport 与真实沙箱基准，**无需消耗任何真实外部 API 配额**：

```bash
uv run pytest -v
```
