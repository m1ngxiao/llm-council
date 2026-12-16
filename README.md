# `llm-council`

**四阶段异构多模型研发流水线（`council forge`）+ 自动收敛去名盲审引擎（`council run`）+ 实时/离线同构单文件战情室（`council --ui`）**

`llm-council` 是一款由 [`uv`](https://docs.astral.sh/uv/) 管理的跨平台多模型协同研发与架构审议 CLI 工具（原生兼容 Windows PowerShell / NTFS、macOS、Linux 与 WSL2 `/mnt/*` 9P 挂载盘）。在任意本地代码仓库执行一条命令，即可按各家前沿模型的能力长板，自动驱动从**多巨头去名盲审决策 → 强契约代码施工蓝图设计 → 隔离 Git Worktree 高吞吐编码 → 测改分离对抗测试与打回热修**的完整工程闭环，并将全链路审计轨迹与可复盘战情室沉淀至本地 `.council/<session_id>/`。

---

## 四阶段异构研发闭环（`council forge`）

```mermaid
flowchart LR
    S1["Stage 1 · 三巨头顶配去名盲审\nGemini 4 Carbon (High)\n+ GPT-6.3 Astra (Max)\n+ Claude Opus 5.5 (High 匿名统稿)"] -->|"FINAL_CONSENSUS.md"| S2["Stage 2 · 施工蓝图强契约编译\nGemini 4 Neon (XHigh)\nagy --mode=plan --json-schema"]
    S2 -->|"IMPLEMENTATION_BLUEPRINT.json"| S3["Stage 3 · 隔离 Worktree 编码\nDeepSeek Flash / Pro (Max)\nclaude --bare + 四级智能选路"]
    S3 -->|"隔离分支 council/<session_id>"| S4["Stage 4 · 测改分离铁面红队验收\nGPT-6.3 Astra (Max)\nSHA-256 源码锁 + AST 反假测审计"]
    S4 -->|"FAIL: 携 session_id 原地热修 (<=3 轮)"| S3
    S4 -->|"PASS: FORGE_REPORT.md + diff"| APPLY["council apply <session_id>\n一键无损合入主工作区"]
```

1. **Stage 1 · 三巨头顶配去名盲审决策（默认 `trinity-max` 预设）**
   - 并发调度 **`Gemini 4 Carbon (High)`**（超长上下文跨模块耦合推演）、**`GPT-6.3 Astra (Max)`**（底层并发锁、状态机与极端边界审查）与 **`Claude Opus 5.5 (High)`**（首席匿名统稿执笔官 `Editor` + 安全契约把关）。
   - 经过物理隔离盲写立论、希腊代号每轮洗牌盲审、`SycophancyGuard` 反讨好红牌校验与隔离沙箱实测探针，收敛输出标准 ADR 终稿 `FINAL_CONSENSUS.md`（遇到帕累托双轨分叉支持 `--pause-on-pareto` 人工拍板选边）。
2. **Stage 2 · 代码施工蓝图强契约编译（Architect）**
   - 调度 **`Gemini 4 Neon (Extra High / xhigh)`**（`agy --effort xhigh --mode=plan --json-schema`）只读扫描目标仓库，将 Stage 1 架构共识与红队残余风险清单编译为精确到文件路径、函数签名、异常边界与验收测试矩阵的 `IMPLEMENTATION_BLUEPRINT.json`。
3. **Stage 3 · Git Worktree 物理隔离沙箱编码（Coder）**
   - 在主工作区外创建独立 `git worktree` 隔离分支 `council/<session_id>`（主仓库 `git status` 零污染），通过 **`claude --bare -p --output-format stream-json`** 无头隔离模式驱动 **`deepseek-flash`**（或 `--coder-model deepseek-pro`，`effort=max`）完成高吞吐编码与自检。
   - **零配置污染**：子进程内存态清空 `ANTHROPIC_AUTH_TOKEN` 及全局 `HTTP_PROXY` / `HTTPS_PROXY` 干扰，动态注入 `SmartDeepSeekRouter` 选定网关的 `ANTHROPIC_BASE_URL` 与密钥，100% 隔离本机日常 `~/.claude/settings.json`，并显式禁用 `git push` / `git remote` / `gh pr` 等远端副作用工具。
4. **Stage 4 · 测改分离对抗测试与闭环热修（Adversarial QA）**
   - 调度 **`GPT-6.3 Astra (Max)`** 进入同一隔离 Worktree 编写边界/破坏性测试并真实执行测试套件。
   - 内置 **业务源码 SHA-256 测改分离锁**（严禁 QA 越权偷改 `src/` 业务代码，一旦检出自动回滚越权改动并转交 Stage 3 正规修复）与 **AST 反假测静态审计**。
   - 若测试未通过或检出真实缺陷，自动携带 Stage 3 的 `session_id`（`claude --bare --resume`）将精准报错堆栈打回 DeepSeek 原地热修（默认最多 `max_fix_loops=3` 轮）；全绿灯 `PASS` 后导出 `implementation.diff` 与可直接归入 Obsidian 知识库的 `FORGE_REPORT.md`，执行 `council apply <session_id>` 即可一键合入主工作区。

---

## 核心定位与设计哲学

1. **轻量纯粹的本地 `.council/<session_id>/` 归档体系 + 动静同构战情室**
   - 不引入重型跨会话外部数据库或 NAS 共享记忆污染，单次审议/研发会话的所有状态均幂等落盘于本地 SQLite WAL（`council.db`）并原子导出静态交付物：
     - `FINAL_CONSENSUS.md`：MADR / ADR 标准架构共识文档（含全席位残余边界风险表或少数派保留意见）。
     - `FORGE_REPORT.md`（`forge` 模式）：兼容 Obsidian 双链与 YAML Frontmatter 的四阶段研发复盘报告。
     - `IMPLEMENTATION_BLUEPRINT.json` & `implementation.diff`（`forge` 模式）：强类型施工契约与通过 QA 验收的纯净 Git 补丁。
     - `council_trace.json`：含相邻草案行级 Diff 与四阶段完整指标的结构化轨迹。
     - `war_room.html`：**瑞士精密实验室台账风格**单文件离线战情室，内嵌完整 `SessionTrace` JSON，双击本地文件即可零后端离线复盘，亦可通过 `council --ui` / `council forge --ui` 实时观看 SSE 直播流、切换帕累托分支或一键点击合入工作区。
2. **三轨官方 CLI 宿主 + 可选 HTTP 接口池合规接入（严禁任何 OAuth 逆向反代）**
   - **`agy` 官方 CLI 通道**：驱动 `Gemini 4 Carbon / Neon` 及 AGY 内置配额的 `Claude Opus 5.5`（`--mode=plan` 只读锁定、`--add-dir` 显式挂载工作区、`--conversation` 跨轮热缓存续接）。
   - **`codex` 官方 CLI 通道**：驱动 `GPT-6.3 Astra` 与 `GPT-6.2 Sol`（Stage 1 强制 `--sandbox read-only` 只读审查；Stage 4 在隔离 Worktree 内开放沙箱真实跑测；全程显式绑定 `-m <model>` 与 `model_reasoning_effort` 防回退）。
   - **`claude` 官方 CLI (`--bare`) 无头通道**：Stage 3 专用内存态隔离驱动企业内网/隧道 Anthropic 兼容网关上的 `DeepSeek Flash / Pro` 等编码模型。
   - **OpenAI 兼容 HTTP 接口池（可选）**：在 `~/.council/providers.toml` 中按需扩展第三方中转或内网推理网关（支持 `responses` 与 `chat_completions` 双协议及防路径穿越只读仓库工具）。**所有配置仅存环境变量名 `api_key_env`，严禁明文密钥落盘或经 API 回显。**

---

## 异构模型分工矩阵与四档预设阵容

### 模型角色与能力边界

| 角色 / 席位 | 模型 ID | 调度通道 | 默认档位 | 核心职责与长板 | 代码级设防护栏 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `carbon`（盲审席） | `gemini-4-carbon` | `agy` | `high` | 超长上下文全仓跨模块依赖图与全局耦合推演 | 只读 `--mode=plan` + 四态选票残余风险硬门槛 |
| `astra`（盲审席 + Stage 4 QA） | `gpt-6.3-astra` | `codex` / HTTP | `max` (`forge` / `trinity-max`)<br>`high` (常规预设) | 底层存储、并发锁、状态机边界审查与对抗测试验收 | Stage 1 只读锁 + Stage 4 业务源码 SHA-256 测改分离锁 & AST 反假测校验 |
| `opus`（首席统稿官 `Editor`） | `claude-opus-5.5` | `agy` | `high` | 去名盲审匿名统稿、接口契约凝练度与安全边界把关 | 反缝合怪铁律（Anti-Frankenstein Clause）+ 执笔官故障自动顺延降级 |
| `neon`（Stage 2 架构师 / 盲审席） | `gemini-4-neon` | `agy` | `xhigh` (Stage 2)<br>`high` (`run` 盲审) | 高速架构蓝图契约编译（Stage 2）、首发破局立论与沙箱探针编写 | Stage 2 严格 JSON Schema 校验；写探针脚本强制交由 `sol` 静态反作弊审计 |
| `deepseek_coder`（Stage 3 编码手） | `deepseek-flash`<br>`deepseek-pro` | `claude --bare` | `max` | 隔离 Git Worktree 内高吞吐代码实现与按 QA 堆栈精准热修 | 独立 Worktree 隔离 + 禁用远端 Git 推送工具 + 四级网关自动探活容灾 |
| `sol`（红队质检 / 探针督察） | `gpt-6.2-sol` | `codex` / HTTP | `high` | 常规审议常驻铁面红队审查与实测探针脚本 AST 反作弊督察 | 检出假指标或裸 `except` 吞异常直接判定 `is_authentic=false` 打回重跑 |

### 四档内置预设阵容（`--preset`）

| 预设名称 | 参会席位 | 默认帕累托取舍倾向 | 适用场景 |
| :--- | :--- | :--- | :--- |
| `trinity-max`（`forge` 默认） | `carbon (high)` + `astra (max)` + `opus (high)`（3 席） | `long_horizon_cohesion`（跨模块长期演进稳健性优先） | **三巨头全顶配异构去名盲审**（宏观依赖图 + 顶配 Astra Max 并发边界 + Opus 匿名统稿） |
| `daily-core`（`run` 默认） | `neon` + `opus` + `sol`（3 席） | `maintainability_first`（可维护性与清晰度优先） | 日常模块方案设计、API 契约重构、CLI 与工具研发 |
| `deep-systems` | `neon` + `opus` + `sol` + `astra`（4 席） | `performance_rigor_first`（吞吐、延迟与事务严密性优先） | 高并发存储、锁协议、异构推理管线与核心算法攻坚 |
| `architecture-5` | `neon` + `opus` + `sol` + `astra` + `carbon`（5 席） | `long_horizon_cohesion`（跨模块长期演进稳健性优先） | 新项目立项、超大型多子系统耦合改造与跨代架构迁移 |

---

## 六道代码级物理护栏

1. **Stage 4 测改分离 SHA-256 源码锁与 AST 反假测审计（`engine/pipeline.py`）**
   - 进入 Stage 4 前对隔离 Worktree 内所有非测试业务源码计算 SHA-256 快照；若验收模型越权修改业务文件，立即自动回滚越权改动并强制打回 Stage 3 由编码模型正规修复。同时对新增/修改的测试文件执行 AST 静态检查，拦截空测试函数、恒真断言（`assert True`）或裸 `except: pass`。
2. **Stage 3 `SmartDeepSeekRouter` 多场景智能选路与 Fake-IP 防抢路（`providers/cli_claude_coder.py`）**
   - 并发探活四级企业内网/SSH 隧道/公网备用网关，严格抹除一切报错与日志中的密钥文本：
     - **在公司局域网（`Tier 0`）**：自动识别真实内网非回环低延迟路由（`<80ms` 且非 Fake-IP），即使本地仍开着家里的 SSH 隧道端口也会自动优先切至工位有线/Wi-Fi 内网直连。
     - **在家办公（`Tier 1` vs `Tier 2`）**：自动检测 Clash / Mihomo TUN 分配的 Fake-IP（`198.18.0.0/15`）——防止经 SOCKS 回环的内网域名以“假低延迟”抢占本地 SSH 专线端口转发（`127.0.0.1:48800`）而引发长流式连接重置。
     - **移动外出无隧道（`Tier 1` 顺延）**：SSH 隧道未开启时自动无缝切换至公网 HTTPS 中继备用入口。
3. **Stage 1 隔离沙箱探针「写审分离」防作弊（`engine/probe.py`）**
   - 实测基准探针在 `git worktree add --detach` 临时沙箱中由 `gemini-4-neon` 编写并真实运行，结束后强制 `worktree remove --force` + `prune`；采集脚本源码、退出码与 `stdout` 后强制交由审计席执行反作弊验真，判定 `is_authentic=false` 自动打回重跑并在战情室标红警示。
4. **反讨好坍缩守卫 `SycophancyGuard`（`engine/guard.py`）**
   - 每张盲审选票入库前均须通过四重硬校验：① 空洞附和正则拦截；② `BLOCK_DEFECT` 必填非空缺陷声明与 `>=25` 字可执行补丁或探针请求；③ `APPROVE` / `CONCUR_WITH_DISSENT` 必填 `>=25` 字具体残余边界风险；④ 立场由阻断转为放行时，`stance_shift_proof` 必须锚定 `PROBE-XX`、`draft_vX`、章节号或源码路径。违规即发红牌打回重审 1 次。
5. **240K 上下文水位线与推理档位护栏（`engine/guard.py`）**
   - 常规审议默认锁定 Codex 席位 `high` 推理档位，仅在 `trinity-max` 与 `forge` 验收席等显式授权 `allow_unsafe_max_effort=true` 的关键决策节点解锁 `max` 顶配推理；单席位累计输入达 `240,000` tokens 时自动触发历史摘要折叠。
6. **未核实阻碍显式暴露与双态断点续跑（`schemas.py` / `orchestrator.py` / `pipeline.py`）**
   - 选票强制上报 `unverified_blockers: list[str]` 跨轮追踪；无论因法定人数不足挂起（`PAUSED_QUORUM_FAILURE`）还是帕累托分叉等待人工拍板（`PAUSED_PARETO_APPROVAL`），均可通过 `council resume` 或 `council forge-resume` 幂等断点续跑。

---

## 快速安装

要求 Python `>= 3.11` 与 [`uv`](https://docs.astral.sh/uv/)：

```bash
# 方式一：全局安装为 CLI 工具（推荐，任意代码仓库可直接执行 `council`）
uv tool install .

# 代码更新后覆盖重装全局 CLI：
uv tool install . --force --reinstall

# 方式二：本地开发环境同步（含 pytest 测试依赖）
uv sync --dev
```

---

## CLI 命令速查

```powershell
# 1. 通道连通性、四级 DeepSeek 编码路由与席位就绪诊断
council doctor

# 2. 四阶段全顶配异构研发流水线（默认 trinity-max 盲审 -> Neon XHigh 蓝图 -> DeepSeek Flash Max 编码 -> Astra Max 验收）
$env:DEEPSEEK_RELAY_API_KEY = "sk-your-relay-key"      # 或在系统环境变量中持久化配置
council forge "为订单回调服务增加幂等去重锁与超时补偿机制" --workspace .

# 3. 三道门禁逐级审批模式（Stage 1 审方案 -> Stage 2 审文件级施工图 -> Stage 3<->4 测试全绿后审合入）
council forge "重构高并发日志落盘模块" --pause-after-stage1 --pause-after-blueprint --workspace .
council forge-resume <forge-session-id> --pause-after-blueprint --workspace .
# （可选：对 Stage 2 施工图提出修改意见并重编）
council forge-resume <forge-session-id> --blueprint-feedback "增加批量刷盘超时配置项" --pause-after-blueprint --workspace .
council forge-resume <forge-session-id> --workspace .

# 4. Stage 4 对抗测试全绿灯通过后，将隔离 Worktree 改动一键合入主工作区
council apply <forge-session-id> --workspace .

# 5. 开启实时 Web 战情室直播四阶段研发，并升级使用 deepseek-pro 编码
council forge "重构高并发日志落盘模块" --ui --coder-model deepseek-pro --pause-on-pareto --max-fix-loops 3

# 6. 纯架构去名盲审模式（仅运行多轮收敛审议并产出 FINAL_CONSENSUS.md，不改代码）
council "重构订单支付回调的幂等事务状态机"                              # 默认 daily-core 预设
council --ui "高并发异步任务队列存储引擎选型" --preset trinity-max --workspace .
council "微服务网关限流算法设计" --seats carbon,astra,opus,corp-relay:gpt-6.2-sol --out-dir ./adr_out

# 7. 纯架构审议断点续跑 & 常驻本地 Web 战情室工作台
council resume <council-session-id> --workspace .
council ui --workspace . --host 127.0.0.1 --port 7860

# 8. 零外部 API 配额离线演示（真实在本地跑 8 线程 SQLite WAL vs JSONL 并发压测与 AST 验真）
council demo --out-dir ./demo_out --ui

# 9. 安装 Antigravity `/council` 技能与多格式附件解包提取器（支持本机全局安装或单仓库安装）
council install-skill --global
council install-skill /path/to/your-repo
```

---

## 通道与流水线配置参考

### 1. `~/.council/providers.toml`（流水线参数、DeepSeek 路由与可选 HTTP 中转池）

> **安全铁律**：所有 `api_key_env` **只允许填写环境变量名**（如 `DEEPSEEK_RELAY_API_KEY`），严禁写入 `sk-...` 明文密钥。配置加载器与 `PUT /api/config` 会自动拦截并剥离任何明文密钥字段，`GET /api/config` 仅返回布尔状态 `api_key_present`。

```toml
default_preset = "daily-core"

[forge]
review_preset = "trinity-max"
architect_model = "gemini-4-neon"
architect_effort = "xhigh"
coder_model = "deepseek-flash"        # 可选: "deepseek-flash" | "deepseek-pro" | "auto-flash" | "auto-pro" | "glm" | "glm-flash"
coder_effort = "max"
qa_model = "gpt-6.3-astra"
qa_effort = "max"
max_fix_loops = 3
pause_on_pareto = false

# Stage 3 智能选路器默认内置以下 4 级路由，亦可在此自定义覆盖：
[[forge.deepseek_routes]]
name = "home-51-tunnel"
label = "家中 SSH 隧道直连 (127.0.0.1:48800)"
anthropic_base_url = "http://127.0.0.1:48800"
openai_base_url = "http://127.0.0.1:48800/v1"
api_key_env = "DEEPSEEK_RELAY_API_KEY"
priority = 1

[[forge.deepseek_routes]]
name = "office-edn-wired"
label = "公司有线内网直连 (10.59.44.9:4001)"
anthropic_base_url = "http://10.59.44.9:4001"
openai_base_url = "http://10.59.44.9:4001/v1"
api_key_env = "DEEPSEEK_INTRANET_API_KEY"
priority = 2

[[forge.deepseek_routes]]
name = "office-cin-wifi"
label = "公司无线内网域名直连 (ssgw.hygon.cn:4001)"
anthropic_base_url = "http://ssgw.hygon.cn:4001"
openai_base_url = "http://ssgw.hygon.cn:4001/v1"
api_key_env = "DEEPSEEK_INTRANET_API_KEY"
priority = 3

[[forge.deepseek_routes]]
name = "public-relay-fallback"
label = "公网 HTTPS 中继备用入口"
anthropic_base_url = "https://intranet.xiaomingwiki.cn"
openai_base_url = "https://intranet.xiaomingwiki.cn/v1"
api_key_env = "DEEPSEEK_RELAY_API_KEY"
priority = 4

# 可选：额外扩展 OpenAI 兼容 HTTP 评审席位池
[[providers]]
name = "corp-relay"
base_url = "https://your-relay.example.com/v1"
api_key_env = "CORP_RELAY_API_KEY"
wire_api = "responses"                # 可选: "responses" | "chat_completions"
models = ["gpt-6.3-astra", "gpt-6.2-sol"]
timeout_sec = 120.0
```

在系统环境变量或终端会话中设置密钥（切勿提交进代码库）：

```powershell
# Windows PowerShell
$env:DEEPSEEK_RELAY_API_KEY = "sk-your-key-here"
$env:DEEPSEEK_INTRANET_API_KEY = "sk-your-intranet-key-here"
```

```bash
# Linux / WSL2 / macOS
export DEEPSEEK_RELAY_API_KEY="sk-your-key-here"
export DEEPSEEK_INTRANET_API_KEY="sk-your-intranet-key-here"
```

### 2. `~/.codex/config.toml`（官方 `codex` CLI 调度 `gpt-6.3-astra` 示例）

```toml
model = "gpt-6.3-astra"
model_provider = "custom"
model_reasoning_effort = "max"

[model_providers.custom]
name = "Custom OpenAI-Compatible Relay"
base_url = "https://your-relay.example.com/v1"
wire_api = "responses"
```

> `llm-council` 在首轮执行与 `exec resume` 续轮时均显式传入 `-m <model_id>` 与目标 `model_reasoning_effort`（例如 `trinity-max` 与 Stage 4 QA 显式锁定 `max`，常规 `daily-core` 锁定 `high`），防止跨轮回退。

---

## 状态机、持久化与本地控制面

### 1. 四态选票与三种可信收敛终局（`engine/orchestrator.py`）

- **四态结构化选票**：
  - `APPROVE`：认可当前草案无硬伤，附 `>=25` 字残余边界风险（`residual_risk`）。
  - `BLOCK_DEFECT`：一票否决硬伤阻断，附非空 `defect_claims` 与可执行 `proposed_patch` 或 `probe_request`。
  - `CONCUR_WITH_DISSENT`：认可主干工程可行但保留替代设计，自动收入终稿《少数派保留意见附录》。
  - `PARETO_DEADLOCK`：实测事实一致、仅目标函数权重冲突（如极致吞吐 vs 极简维护）。
- **三种收敛终局**：`UNANIMOUS`（全票通过）、`ROUGH_CONSENSUS`（零阻断含保留意见）、`PARETO_FORK`（连续 2 轮同议题帕累托僵局自动封板，锁定共享主干并生成带量化反转阈值的 Branch A / Branch B 双分支规格）。

### 2. SQLite WAL 幂等存储与跨平台进程组管控（`storage.py` / `process_utils.py`）

- 开启 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`，全表主键/唯一键 `ON CONFLICT ... DO UPDATE` 幂等落盘。
- **WSL2 `/mnt/*` 自动热库重定向**：检测到 `drvfs` / `9p` 挂载盘时，活跃期 SQLite 热库自动建在原生 ext4 `~/.cache/llm-council/runtime/`，每阶段收盘 `PRAGMA wal_checkpoint(TRUNCATE)` 后经临时文件 + `fsync` + `os.replace` 原子同步回目标仓库 `.council/<session_id>/`。
- **跨平台进程树安全回收**：所有 CLI 子进程统一注入 `stdin=DEVNULL` 防管道挂起；Windows 采用 `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`，POSIX 采用 `start_new_session=True` + `os.killpg(SIGTERM -> SIGKILL)`。

### 3. 本地 FastAPI REST & SSE 控制面（`server.py`）

| 端点 | 方法 | 说明 |
| :--- | :--- | :--- |
| `/` | `GET` | 返回 Live API 模式的单文件战情室 `war_room.html` |
| `/api/doctor` | `GET` | 并发探测 `agy`、`codex`、`claude (--bare)`、四级 DeepSeek 路由与 HTTP 中转池就绪状态 |
| `/api/config` | `GET` / `PUT` | 读取与脱敏更新 `~/.council/providers.toml`（严禁明文密钥入库或回显） |
| `/api/sessions` | `GET` / `POST` | 列出历史会话 / 启动后台审议（`mode="review"`）或四阶段研发流水线（`mode="forge"`） |
| `/api/sessions/{session_id}` | `GET` | 返回完整 `SessionTrace`（含相邻草案行级 `draft_diffs` 与 `forge` 四阶段状态） |
| `/api/sessions/{session_id}/stream` | `GET` | 标准 `text/event-stream`（SSE），支持断线重连历史快照回放与实时阶段心跳推送 |
| `/api/sessions/{session_id}/adopt-branch` | `POST` | 在 `PARETO_FORK` 终局下一键切换采纳 `branch_a` / `branch_b` 并原子重写归档产物 |
| `/api/sessions/{session_id}/apply-forge` | `POST` | 将已通过 Stage 4 验收的 `forge` 会话隔离 Worktree 改动一键合入主工作区 |

---

## 仓库目录结构

```text
src/council/
├── __init__.py                  # 包版本与核心导出
├── config.py                    # providers.toml 校验、五席默认配置、四档预设、Forge 与四级 DeepSeek 路由定义
├── schemas.py                   # Pydantic v2 契约（四态选票、施工蓝图 ImplementationBlueprint、QAVerdict、SSE 信封）
├── process_utils.py             # 跨平台进程组管控、流式心跳看门狗与进程树强杀回收
├── storage.py                   # SQLite WAL 幂等存储、WSL2 /mnt/* 热库重定向、行级 Diff 与原子归档导出
├── server.py                    # FastAPI REST & SSE 控制面、全通道 doctor 诊断、分支切换与一键 Apply
├── skill_assets.py              # Antigravity `/council` 三道门禁技能模板与 PPTX/DOCX/XLSX/ZIP 零依赖提取脚本
├── cli.py                       # `council` 命令入口（forge / forge-resume / apply / run / resume / ui / doctor / demo / install-skill）
├── providers/
│   ├── base.py                  # SeatProvider 抽象基类、子进程桥接与结构化 JSON 提取器
│   ├── cli_agy.py               # 官方 agy CLI 无头驱动（--mode=plan / --effort xhigh / --conversation）
│   ├── cli_codex.py             # 官方 codex CLI 驱动（只读评审沙箱 + Stage 4 Worktree 实测验收）
│   ├── cli_claude_coder.py      # 官方 claude --bare 无头编码驱动 + SmartDeepSeekRouter 智能探活选路器
│   └── http_openai.py           # OpenAI 兼容 HTTP 驱动（Responses / Chat Completions + 防穿越只读仓库工具）
├── engine/
│   ├── guard.py                 # SycophancyGuard 四重红牌审计 + 240K 上下文水位线与推理档位守卫
│   ├── probe.py                 # git worktree --detach 隔离沙箱基准探针 + AST 反作弊督察
│   ├── orchestrator.py          # 多轮去名盲审收敛状态机、法定人数保护与帕累托 ADR 渲染器
│   └── pipeline.py              # Forge 四阶段研发编排器、测改分离 SHA-256 源码锁、打回热修闭环与一键合入
└── ui/
    └── war_room.html            # 动静同构零构建单文件战情室（支持盲审矩阵 + Forge 四阶段流水线视图）
tests/
├── test_providers.py            # agy / codex argv 绑定、流解析与 HTTP 只读工具防路径穿越测试
├── test_guard.py                # SycophancyGuard 四重规则与 240K / 推理档位护栏测试
├── test_probe.py                # git worktree 零污染清理与探针反作弊打回重跑测试
├── test_orchestrator.py         # 三种收敛终局、法定人数挂起与断点续跑测试
├── test_storage.py              # SQLite WAL 幂等写入、WSL2 挂载盘检测重定向与进程树超时回收测试
├── test_server_and_cli.py       # FastAPI REST & SSE、密钥脱敏、静态战情室安全转义与 CLI 子命令测试
└── test_forge_pipeline.py       # Forge 四阶段闭环、SmartDeepSeekRouter 选路与 Fake-IP 降级、SHA-256 源码锁与 Apply 测试
```

---

## 运行自动化测试

全部 100 项单元与集成测试均基于本地模拟 CLI、Mock Transport 与真实隔离沙箱运行，**零外部 API 配额消耗**：

```bash
uv run pytest -v
```
