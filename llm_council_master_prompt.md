# `llm-council` 多模型自动收敛与实时战情室开发总控 Prompt（供 `agy cli` 直接执行）

> **使用方式**：新建一个空目录（如 `E:\Workspace\agy_cli\llm-council` 或 WSL2 对应工作区），进入目录后将本文件保存为 `PROMPT.md`，在 `agy`（建议开启 `auto` 模式）中输入：
> `请完整阅读当前目录下的 PROMPT.md，严格按照其中的架构契约、模型边界护栏、四态收敛状态机与高审美前端规范，从零完成整个仓库的开发、全套自动化测试验证与 Git 初始化提交。`

## 1. 任务目标与总体形态定位

你现在是一名资深系统架构师与全栈工程师。请从零构建一个可直接推送到 GitHub 开源/私有仓库的生产级工具项目 **`llm-council`**（由 [uv](https://www.google.com/search?q=https%3A%2F%2Fdocs.astral.sh%2Fuv%2F) 管理包与全局命令行入口 `council`）。

项目的核心形态是 **「GitHub 命令行工具仓 + 内置本地实时 Web 战情室 (`council --ui`) + 零依赖单文件静态战情室导出」**（交互体验对标 `vitest --ui`、`tensorboard` 与 [karpathy/llm-council](https://github.com/karpathy/llm-council)）：

1. **终端就地唤醒**：开发者在任意本地代码仓库执行 `council "架构方案命题"`（无头模式）或 `council --ui "架构方案命题"`（自动启动本地 `127.0.0.1` 异步服务并弹出浏览器实时观看全过程），也可通过 `council install-skill <目标仓库>` 生成 [Antigravity CLI 工作区技能](https://antigravity.google/docs/cli/gcli-migration/) `.agents/skills/council/SKILL.md`，支持在 `agy` 中直接输入 `/council` 触发。
2. **双轨合规接入（严禁 OAuth 逆向反代）**：
   - **本机官方 CLI 宿主通道**：直接调用本机已登录 Google AI Ultra 的官方 `agy` 二进制进程（调度 `Gemini 4 Neon`、`Gemini 4 Carbon`、`Claude Opus 5.5`）以及本机官方 `codex` 二进制进程（调度 `GPT-6.2 Astra`、`GPT-6.2 Sol`）。严格遵守 [Google AI Ultra 消费者订阅条款](https://discuss.ai.google.dev/t/clarifying-headless-agy-cli-usage-with-gemini-subs-not-api/203835) 与 [Antigravity ACP 宿主规范](https://github.com/google-antigravity/antigravity-cli/issues/1493)，**绝不提取、抓取或反代 OAuth Token**。
   - **OpenAI 兼容 HTTP 接口池**：支持在 `~/.council/providers.toml` 或 Web 设置抽屉中配置任意第三方中转站或企业内网推理服务的 `base_url`、`api_key_env`（环境变量名引用，严禁明文落盘进仓库）及模型列表，兼容 `/v1/responses` 与 `/v1/chat/completions`。
3. **跨平台原生兼容**：必须同时兼容 **Windows 原生环境（PowerShell / NTFS）** 与 **WSL2（Ubuntu / ext4 及 `/mnt/*` 9P 挂载盘自动识别）**。
4. **全程无人值守收敛 + 动静分离归档**：辩论启动后无需人工中途打字干预；讨论过程通过 Server-Sent Events（SSE）在本地 Web 战情室实时直播；收敛封板后自动在目标项目的 `.council/<session_id>/`（或指定 `--out-dir`）生成 `FINAL_CONSENSUS.md`、`council_trace.json` 以及**内嵌完整会话数据、零外部后端依赖的单文件 `war_room.html`**，方便直接随 PR 归档或发给手机/桌面端同事点开复盘。

## 2. 仓库目录结构与工程配置

请严格按以下模块划分组织代码仓库（使用 `src/` 布局）：

- `pyproject.toml` — Python `>=3.11`，声明 `[project.scripts] council = "council.cli:main"`；运行时依赖保持精简：`fastapi`、`uvicorn`、`httpx`、`pydantic>=2.0`、`tomli-w`；开发测试依赖：`pytest`、`pytest-asyncio`。
- `.gitignore` — 忽略 `.venv/`、`__pycache__/`、`*.pyc`、`.env`、`providers.local.toml`、`*.db`、`*.db-wal`、`*.db-shm`、`.council/`、`dist/`。
- `README.md` — 中文工程文档，包含设计理念、五模型分工表、快速安装（`uv tool install .`）、`~/.codex/config.toml` 中转站配置示例、CLI 命令速查与架构说明。
- `src/council/__init__.py` — 版本号与包导出。
- `src/council/config.py` — 读取与校验 `~/.council/providers.toml`，定义五模型默认元数据、三档出场预设（Presets）与安全脱敏序列化方法。
- `src/council/schemas.py` — 所有 Pydantic 数据模型与导出的严格 JSON Schema（四态选票 `Ballot`、探针请求 `ProbeRequest`、探针回执 `ProbeReceipt`、反作弊审查 `ProbeAuditResult`、SSE 事件信封 `CouncilEvent`、终局状态 `ConvergenceOutcome`）。
- `src/council/storage.py` — 基于 Python 标准库 `sqlite3` 的 WAL 模式状态存储、WSL2 `/mnt/*` 挂载盘检测与热库重定向、幂等断点恢复及 JSON/Markdown/HTML 导出器。
- `src/council/process_utils.py` — 跨平台子进程组安全管控（POSIX `start_new_session=True` + `os.killpg`；Windows `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F` 兜底），彻底杜绝超时后孙进程残留死锁管道。
- `src/council/providers/base.py` — 抽象基类 `SeatProvider`，统一封装会话 ID 续接、流式心跳回调、Token 与缓存命中统计。
- `src/council/providers/cli_agy.py` — 官方 `agy` CLI 无头驱动器（支持 `json` 与 `stream-json` 双解析、热缓存 `--conversation` 续接）。
- `src/council/providers/cli_codex.py` — 官方 `codex` CLI 无头只读沙箱驱动器（支持 `codex exec` 首轮取 `thread_id` 与 `codex exec resume -m` 强制模型绑定续接）。
- `src/council/providers/http_openai.py` — 通用异步 OpenAI 兼容接口驱动器（支持 Responses API 与 Chat Completions API 自动切换，内置轻量只读仓库目录树与按需读文件工具循环，使纯 API 模型也能核查本地源码）。
- `src/council/engine/guard.py` — 反讨好坍缩结构化审计器（`SycophancyGuard`）与模型边界参数护栏校验器。
- `src/council/engine/probe.py` — `git worktree add --detach` 物理隔离沙箱实测执行器（`Neon` 编写执行 + `Sol` 源码反作弊督察）。
- `src/council/engine/orchestrator.py` — 多轮演进草案状态机、四态选票汇总、僵局检测器（`StalemateDetector`）、反缝合怪统稿器与帕累托双轨封板引擎。
- `src/council/server.py` — 本地 FastAPI 服务（提供 REST 控制面、SSE 实时事件流推送、通道连通性探活、帕累托分支一键切换导出）。
- `src/council/ui/war_room.html` — 零前端打包构建步骤的高审美单文件战情室模板（同时兼容「连接本地 FastAPI SSE 实时直播」与「注入静态 JSON 离线独立浏览」双运行模式）。
- `src/council/cli.py` — 命令行入口，支持子命令：`run`（默认主流程）、`ui`（打开常驻战情室工作台）、`doctor`（检测本机 `agy`、`codex`、HTTP 中转站连通性与可用模型）、`demo`（在本地真实跑一次 SQLite WAL vs JSONL 并发压测探针并生成完整演示报告）、`install-skill`（一键向指定仓库安装 `/council` 技能）。
- `tests/` — 完整的单元与端到端集成测试套件（使用本地可控的模拟 CLI 脚本与 Mock HTTP Transport，无需消耗真实外部额度即可 100% 跑通所有状态分支）。

## 3. 双 CLI 与 HTTP 通道精确协议规范（严禁写错参数语法）

### 3.1 `agy` CLI 驱动规范（`cli_agy.py`）

根据已核实的 [Antigravity CLI 无头输出规范](https://www.google.com/search?q=https%3A%2F%2Fgithub.com%2Fbaton-orchestrator%2Fbaton)（参考社区实测 [baton#1088](https://github.com/philipreese/baton/issues/1088) 与 [hermes-agent#101073](https://github.com/NousResearch/hermes-agent/issues/101073)）以及 [Google 开发者论坛关于 Ultra 热缓存配额的说明](https://discuss.ai.google.dev/t/headless-agy-p-quota-consumption-vs-interactive-cli-on-google-ai-ultra-krw-300-000-mo/198073)，必须严格执行以下参数拼装规则：

1. **辩论与审校期只读锁定**：传 `--mode=plan`（对应 [Antigravity 执行模式文档](https://antigravity.google/docs/cli/modes/)，只允许读取探索代码库，禁止在辩论阶段修改主工作区任何源码文件）。
2. **显式挂载工作区目录**：必须显式传 `--add-dir <workspace_dir>`（仅设置子进程 `cwd` 不传 `--add-dir` 会导致 `agy` 退回临时目录）。
3. **严禁传入不支持的 Claude 风格参数**：**绝对不要传 `--verbose`**（`agy` 会直接以 `rc=2` 报错退出）。
4. **`-p` 参数必须置于 `argv` 数组末尾**：`agy` 的 `-p "<prompt>"` 接收紧随其后的字符串值且应当放在所有标志位最后；切勿将空 `-p` 与 `stdin` 混用。
5. **跨轮次热缓存保活（保护 Ultra 配额）**：
   - 第 1 轮调用后，从返回的 JSON 信封中提取 `"conversation_id"`。
   - 第 2 轮及后续轮次针对同一席位调用时，必须携带 `--conversation <conversation_id>`（参见 [Antigravity 会话管理文档](https://antigravity.google/docs/cli/conversations/)），以复用服务端 `cache_read_tokens`，避免每轮冷启动消耗 2.5～7.2 倍的 5 小时/周配额。
6. **流式进度与结果解析**：
   - 结构化选票轮次传入 `--output-format json --json-schema <temp_schema_file.json>`（或 `--output-format stream-json` 实时捕获 `init`、`step_update` 心跳推送给前端 SSE，再从终态 `result` 事件读取 `structured_output`、`response` 与 `usage`）。
   - **完成态判定铁律**：以成功解析到包含 `response` / `structured_output` 的终态 `result` 事件为准，不要仅凭非零退出码误判重试；同时注意规避 [agy v1.5.10 历史错误状态透传问题](https://discuss.ai.google.dev/t/bug-v1-5-10-regression-stream-json-result-event-leaks-ancient-historical-errors-from-transcript-dag-into-successful-active-turns/201968)，只要当前轮 `response` 非空且符合 Schema 即视为有效响应。

### 3.2 `codex` CLI 驱动规范（`cli_codex.py`）

根据 [OpenAI Codex 非交互模式文档](https://learn.chatgpt.com/docs/non-interactive-mode)、[Codex 沙箱安全规范](https://www.codex-docs.com/en/docs/agent-approvals-security) 与 [Codex 第三方中转站配置方法](https://qcode.cc/codex-cli-third-party-api-setup)：

1. **第 1 轮启动命令**：
   `codex exec -m <model_id> -c model_reasoning_effort="<effort>" --sandbox read-only --json "<prompt>"`
   逐行解析 stdout 的 JSONL 事件流：
   - 从 `{"type": "thread.started", "thread_id": "..."}` 提取并持久化 `thread_id`。
   - 捕获中间工具调用事件（用于前端 SSE 展示“正在查阅某某文件”）。
   - 从 `item.completed` 提取最终回答文本，从 `turn.completed` 提取 `usage`（`input_tokens`、`cached_input_tokens`、`output_tokens`）。
2. **第 2..N 轮续聊命令（防模型回退 Bug）**：
   `codex exec resume -m <model_id> -c model_reasoning_effort="<effort>" --json <thread_id> "<prompt>"`
   **强制要求**：每次 `resume` 必须显式附带 `-m <model_id>` 与 `-c model_reasoning_effort=...`，规避 [codex#32061](https://github.com/openai/codex/issues/32061) 中 `resume` 自动回退到 `~/.codex/config.toml` 默认模型的缺陷。
3. **前缀稳定性保护**：针对 [GPT-6.2 Responses API 缓存规则](https://www.lindy.ai/blog/gpt-6-2-astra)，同一会话中途严禁篡改系统级前缀或切换模型，确保稳定命中 `$0.10 / $0.40` 每百万 Token 的缓存读取档。

### 3.3 OpenAI 兼容 HTTP 通道（`http_openai.py`）

- 读取 `~/.council/providers.toml` 中用户定义的任意接口提供商（包含 `name`、`base_url`、`api_key_env`、`wire_api = "responses" | "chat_completions"`、`models`）。
- 请求头与超时：设置合理的连接与读取超时，对 `429` / `502` / `503` 实施最多 2 次指数退避重试。
- 为弥补纯 HTTP 接口无法像本地 CLI 一样自动读仓库的差距，内置 2 个严格的**只读本地工具**（`list_repo_files` 与 `read_repo_file`，严格校验 `Path.resolve().is_relative_to(workspace_dir)` 防止路径穿越），允许 HTTP 模型在最多 4 步工具调用内自行查阅目标仓库关键源码。

## 4. 五模型能力边界、出场预设与三条物理护栏

工具内置的默认席位分工、出场预设与防坑逻辑必须严格依据五款模型的实测能力边界编码落盘：

| 模型 ID | 归属通道 | 核心实测强项与主战场 | 必须代码级设防的实测短板 | 默认席位角色 |
| :--- | :--- | :--- | :--- | :--- |
| `gemini-4-neon` | `agy` | 输出极快（`~110 tok/s`），[KingBench 4 工程榜第 2](https://www.mindstudio.ai/blog/gemini-4-neon-vs-claude-opus-gpt-6-2)，首轮成型率 `70%–95%`，单任务成本比 Carbon 低 `32%+`（[Google Blog](https://blog.google/innovation-and-ai/models-and-research/gemini-models/introducing-gemini-4-neon/)） | 乐观路径思维：曾漏掉 7 处容器符号链接逃逸、误用已停服旧 API 并静默伪造默认数据、写测试脚本会硬编码走捷径（[MindStudio](https://www.mindstudio.ai/blog/gemini-4-neon-vs-claude-opus-gpt-6-2)） | 首发破局主创席 + 隔离沙箱探针编码执行手 |
| `gemini-4-carbon` | `agy` | 领跑 **Agents' Last Exam** 与超长上下文依赖图推理 **GraphWalks**（[Lindy 对比](https://www.lindy.ai/blog/gemini-4-neon-vs-gemini-4-carbon)） | 速度慢（`~55 tok/s`），单工程 Token 消耗高达 Neon 的数倍至十倍，高频开启易耗尽 Ultra 5 小时窗口 | 按需启用的超大型跨模块全局耦合推演席 |
| `claude-opus-5.5` | `agy` | [Vals 综合榜第 1](https://www.vals.ai/models/anthropic_claude-opus-5-5)，严防容器/路径安全逃逸，生成结构最凝练可读（[AGC078 实测](https://www.reddit.com/r/GeminiAI/comments/1y23hh9/the_battle_of_the_medium_efforts_in_pure/)） | [强制自适应思考不可关闭](https://platform.claude.com/docs/en/models/opus-5-5/whats-new-opus-5-5)；科学计算弱于 Astra（[Valletta](https://vallettasoftware.com/blog/post/claude-opus-5-5-release-date)）；在 `agy` 内走独立配额池且单轮消耗较快（[AI Agent Lab #9](https://medium.com/@iamsupcat/google-antigravity-cli-agy-on-a-mac-install-first-run-gemini-4-hydrogen-speed-and-quota-test-8b7964ec3d58)） | 常驻首席统稿执笔官（Editor）+ 安全与契约把关席 |
| `gpt-6.2-astra` | `codex` / HTTP | AA 智能指数 `62`，领跑 `Terminal-Bench-Science 0.1` 与跨服务根因诊断（[OpenAI 文档](https://learn.chatgpt.com/docs/whats-new/gpt-62-astra-sol)、[CodeRabbit 评测](https://www.coderabbit.ai/blog/gpt-6-2-sol-and-astra-review)） | 价格为 Sol 的 4 倍；输入超 `272K` 触发整单双倍计费；`max` 档事实幻觉率 `59%`（[Lindy GPT-6.2](https://www.lindy.ai/blog/gpt-6-2-astra)）；遇缺失文件有 `22.28%` 概率瞒报阻碍（[Reddit 汇总](https://www.reddit.com/r/codex/comments/1xys0fr/gpt_62_astra_is_equivalent_to_6_in_coding_62_sol/)） | 攻坚级底层存储、并发锁与硬核算法架构席 |
| `gpt-6.2-sol` | `codex` / HTTP | 成本仅 Astra 的 1/4（`$2/$10`），[OpenAI 官方指定 PR 审查主力](https://learn.chatgpt.com/docs/whats-new/gpt-62-astra-sol)，纯算法解题最快且内存最省 | 面对极短模糊提示从零规划大项目不如 Astra（[CodeRabbit](https://www.coderabbit.ai/blog/gpt-6-2-sol-and-astra-review)），适合对着明确靶子找硬伤 | 全勤常驻铁面红队质检官 + 探针脚本反作弊督察 |

### 4.1 内置三档出场阵容预设（`--preset` 及 Web 顶栏一键切换）

1. **`daily-core`（默认日常档，3 席）**：`gemini-4-neon (high)` + `claude-opus-5.5 (high)` + `gpt-6.2-sol (high)`。默认帕累托取舍倾向：`maintainability_first`（可维护性与清晰度优先）。适用于日常模块方案、接口重构与工具研发。
2. **`deep-systems`（底层系统与算法攻坚档，4 席）**：`daily-core` + `gpt-6.2-astra (high)`。默认帕累托取舍倾向：`performance_rigor_first`（吞吐、延迟与事务严密性优先）。适用于高并发存储、异构推理管线、算子与内存调度方案。
3. **`architecture-5`（立项与跨子系统重构满贯档，5 席）**：`deep-systems` + `gemini-4-carbon (high)`。默认帕累托取舍倾向：`long_horizon_cohesion`（跨模块演进稳健性优先）。适用于新项目立项或超大型多模块联动改造。
4. 同时支持用户在 Web 战情室或 CLI `--seats` 自定义任意参会组合（包括混编 HTTP 接口池中的外部模型）。

### 4.2 引擎层必须写死的三条模型防坑护栏

1. **护栏一：沙箱探针「写审分离」防 `Neon` 作弊（`probe.py`）**
   - 当某轮选票请求实测探针时，引擎使用 `git worktree add --detach <temp_dir>`（非 Git 目录则复制最小必要配置至系统临时目录）创建与主工作区物理隔离的沙箱，调用 `agy --model gemini-4-neon --effort high --mode=auto` 编写基准/验证脚本并真实运行。
   - **强制验真步骤**：探针收集完脚本源码与真实 `stdout`/`exit_code` 后，必须调用 `gpt-6.2-sol` 对探针脚本源码执行一次轻量静态审计（输出 `ProbeAuditResult: {is_authentic: bool, cheat_flags: list[str], audit_note: str}`），检查是否存在硬编码假数据、吞掉异常返回成功或跳过被测分支。若 `is_authentic == False`，自动打回重跑一次并在战情室高亮标记，绝不让伪造测试污染决策。
2. **护栏二：`codex` / GPT-6.2 `240K` 水位警戒与 `high` 推理档锁（`guard.py`）**
   - 默认将 `gpt-6.2-astra` 与 `gpt-6.2-sol` 的推理档位锁定在 `high`（除非用户显式强制覆盖，禁止默认推上 `max` 以规避高幻觉区）。
   - 实时累计单会话 `input_tokens`：一旦接近 `240,000` tokens（距 `272K` 双倍计费悬崖留出安全余量），自动压缩历史轮次摘要并提示模型改用按需只读文件检索，禁止整仓文本暴力灌入。
3. **护栏三：强制披露未核实阻碍专治 `Astra` 瞒报（`schemas.py`）**
   - 在选票 JSON Schema 中强制包含必填字段 `unverified_blockers: list[str]`（要求列出任何找不到的文件、未确认的外部版本或环境假设），若非空则由状态机显式展示或转化为下一轮核查项。

## 5. 四态选票、反讨好守卫与帕累托双轨收敛状态机

### 5.1 完整状态流转阶段（`orchestrator.py`）

- **Stage 1：物理隔离盲写立论（Round 1）**
  并发调度所有参会席位只读探查本地仓库，独立输出初始技术方案（严禁任何席位在完成初稿前看到其他席位内容，彻底消除锚定偏见）。
- **Stage 2：匿名统稿生成基准草案 `draft_v1.md`**
  将所有初稿剥离模型身份、随机映射为希腊代号（`席位 Alpha` ～ `席位 Epsilon`），交由首席执笔官（默认 `claude-opus-5.5`；若配额受限自动降级由第二顺位执笔席接管）整合起草结构完整的《演进共识草案 `draft_v1.md`》，明确列出已统一骨架与待辩争议点。
- **Stage 3：去名盲审、四态投票与实测探针循环（Round 2 .. `max_rounds`，默认上限 6 轮）**
  每轮重新用随机种子打乱各席位的希腊代号映射，所有席位针对最新 `draft_vN.md` 及上一轮探针回执输出符合严格 JSON Schema 的四态选票（借鉴 [IETF RFC 7282 粗略共识原则](https://www.rfc-editor.org/rfc/rfc7282)）：

| 选票枚举值 | 精确工程语义与触发门槛 | 状态机裁决行为 |
| :--- | :--- | :--- |
| `APPROVE` | 完全认可当前主推方案且确认无未决技术缺陷 | 计入完全赞成票；仍必须提供不少于 25 字的具体 `residual_risk`（残余边界风险与触发阈值） |
| `BLOCK_DEFECT` | **事实或工程硬伤阻断**：指明草案会导致死锁、丢数据、安全漏洞、接口契约矛盾，或关键性能假设未经证实 | **一票否决，严禁收敛**：哪怕其余席位全部赞成，也必须触发实测探针或执笔补丁修订以消除该硬伤 |
| `CONCUR_WITH_DISSENT` | **保留异议但放行（粗略共识）**：承认当前主方案在工程上完全可行、无硬伤，但认为另一路径在特定维度更优 | **允许收敛**：不强迫主方案改稿，将该席位的替代设计与理由完整收入终稿《少数派保留意见书》 |
| `PARETO_DEADLOCK` | **帕累托目标权重死锁**：双方均认可同一组代码事实与探针实测数据，但一方坚持极致性能、另一方坚持极简维护 | 进入僵局检测器计数；满足零硬伤 + 连续两轮零增量证据时触发「帕累托双轨优雅封板」 |

### 5.2 反讨好坍缩守卫（`SycophancyGuard`）四重硬校验

每一张选票入库前必须经过 `SycophancyGuard.audit_ballot()` 代码级校验，不合格选票立即向该席位发回拦截重审指令（最多重审 1 次），并将拦截记录写入 `guard_events` 实时推送到前端：

1. **客套废话正则拦截**：摘要命中“完全同意且无懈可击 / 没有任何问题 / 全盘采纳 / 被对方说服”等无信息量讨好模式时直接打回。
2. **阻断补丁完整性校验**：投 `BLOCK_DEFECT` 时，`defect_claims` 不能为空，且 `proposed_patch` 必须包含不少于 25 字符的可执行修改条款或具体 `probe_request`。
3. **赞成票残余风险校验**：投 `APPROVE` 或 `CONCUR_WITH_DISSENT` 时，`residual_risk` 长度不得少于 25 字符，必须写明方案在何种并发规模、数据量或故障条件下会触及边界。
4. **立场反转证据锚点锁**：若某席位上一轮投 `BLOCK_DEFECT`，本轮改投 `APPROVE` 或 `CONCUR_WITH_DISSENT`，`stance_shift_proof` 字段必须显式引用具体的实测探针编号（如 `PROBE-01`）、仓库代码文件路径或最新草案修订章节（如 `draft_v2` 第 2 节）作为改口依据；纯主观表态一律打回。

### 5.3 僵局检测器、反缝合怪铁律与三种优雅终局

1. **争议指纹追踪（`StalemateDetector`）**：要求模型为每条异议填写规范化短标识 `dispute_topic`。当某轮满足：
   - 全场 `BLOCK_DEFECT == 0`（所有技术硬伤已清零）；
   - 存在 `PARETO_DEADLOCK` 选票，且同一争议主题已连续 **2 轮**出现、本轮无任何席位提出新的 `needs_empirical_probe = true`（即实测数据已穷尽，纯属目标函数权重冲突）；
   状态机立即停止空转，进入 **`CONVERGED_PARETO_FORK`（帕累托双轨封板）**。
2. **反缝合怪统稿铁律（Anti-Frankenstein Clause）**：在执笔官修订提示词与终稿合成提示词中严令禁止“为了拉拢选票把两套冲突架构双写并存或叠加无意义的运行时兼容层”。
3. **三种可信终局产物结构**（遵循 [Martin Fowler ADR 重评触发器](https://martinfowler.com/bliki/ArchitectureDecisionRecord.html) 与 [MADR 规范](https://www.adr.zone/compare-formats)）：
   - `UNANIMOUS`（全员 `APPROVE`）：输出唯一主方案 + 全席位残余边界风险汇总表。
   - `ROUGH_CONSENSUS`（`APPROVE` + `CONCUR_WITH_DISSENT`，零 `BLOCK_DEFECT`）：输出纯净主方案 + 《少数派保留意见与重评触发条件附录》。
   - `PARETO_FORK`（帕累托双轨封板）：锁定全员已达成一致的公共架构主干（Shared Trunk），按当前 Preset 倾向给出默认推荐分支（Branch A）的完整落地规格，同时在独立结构化区块给出备选分支（Branch B）的完整替换规格与**量化反转阈值（Flip Trigger，如 QPS、延迟、团队维护工期阈值）**，供用户在 Web 战情室顶栏一键切换导出。
4. **法定人数保护（Quorum Guard）**：严禁静默跳过超时崩溃席位制造“假全票通过”。若参会席位 `>= 4`，至少须 `N - 1` 席响应且所有配置的硬核审计通道至少 1 席在场；若低于法定人数则将状态置为 `PAUSED_QUORUM_FAILURE`，支持 `council resume <session_id>` 从已落盘的上一轮幂等续跑。

## 6. SQLite WAL 状态存储与 WSL2 跨盘保护（`storage.py`）

1. 运行时数据库开启：`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`。
2. 核心表结构必须包含唯一幂等约束：
   - `sessions(session_id PRIMARY KEY, created_at, workspace_dir, question, preset, status, outcome_type, active_branch, final_markdown)`
   - `seat_sessions(session_id, seat_id, cli_type, model_id, remote_session_id, input_tokens, cached_tokens, output_tokens, PRIMARY KEY(session_id, seat_id))`
   - `round_ballots(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id, round_num, seat_id, blind_alias, verdict, ballot_json, guard_intercepted, guard_note, elapsed_sec, UNIQUE(session_id, round_num, seat_id))`
   - `draft_versions(session_id, version_num, label, author_model, changelog, content, PRIMARY KEY(session_id, version_num))`
   - `empirical_probes(probe_id, session_id, round_num, triggered_by, title, hypothesis, script_code, command, exit_code, stdout_text, metrics_json, audit_json, empirical_verdict, PRIMARY KEY(session_id, probe_id))`
3. **WSL2 `/mnt/*` 9P 挂载盘自动保护**：启动时检测存储路径是否位于 Linux `/mnt/` 下的 Windows 挂载分区（可通过 `/proc/mounts` 检测 `drvfs` / `9p`）。若是，自动将活跃期 SQLite 文件创建在 `~/.cache/llm-council/runtime/<session_id>.db` 原生 ext4 文件系统上，每轮结束及收盘时先执行 `PRAGMA wal_checkpoint(TRUNCATE);` 并关闭写事务，再原子复制 `.db` 及导出的静态归档文件回目标项目 `.council/<session_id>/`，彻底规避跨界文件锁与 `-shm` 损坏隐患。

## 7. 本地实时 Web 战情室与高审美前端规范（`server.py` + `war_room.html`）

### 7.1 FastAPI 实时服务接口（`server.py`）

- `GET /` — 返回战情室单页应用 `war_room.html`（处于 Live API 模式）。
- `GET /api/doctor` — 异步探测本机 `agy --version`、`codex --version` 及 `~/.council/providers.toml` 中各 HTTP 通道状态，返回脱敏后的可用席位列表。
- `GET /api/config` & `PUT /api/config` — 读取与更新 `~/.council/providers.toml`（HTTP 中转站 `base_url`、`api_key_env`、自定义模型编组与默认 Preset；API 返回时严禁回显任何环境变量密钥明文）。
- `GET /api/sessions` & `GET /api/sessions/{session_id}` — 列出历史审议会话与完整详情（含服务端预计算的相邻草案版本行级 Diff）。
- `POST /api/sessions` — 提交 `{question, workspace_dir, preset, custom_seats, max_rounds}` 异步启动后台审议协程，立即返回 `session_id`。
- `GET /api/sessions/{session_id}/stream` — 标准 `text/event-stream`（SSE），实时推送：`round_started`、`seat_heartbeat`（正在检查哪个文件/思考中）、`guard_intercepted`（红牌拦截重审告警）、`ballot_submitted`、`probe_started`、`probe_audited`、`draft_updated`、`session_completed`。
- `POST /api/sessions/{session_id}/adopt-branch` — 在 `PARETO_FORK` 终局下，支持用户点击一键切换采用 `branch_a` 或 `branch_b` 作为主导出方案，并实时重写 `FINAL_CONSENSUS.md` 与静态 `war_room.html`。

### 7.2 视觉设计系统：瑞士精密实验室台账风格（Swiss Precision Laboratory Ledger）

前端代码必须展现刻意、克制的高级设计感，**严禁出现常见 AI 模板套路**（禁止 `#F4F1EA` 暖米黄配陶土橙色、禁止黑底荧光绿赛博风、禁止全大写字距拉开的无意义装饰小眉标、禁止千篇一律的大圆角软阴影 SaaS 卡片堆砌、禁止使用原生 `alert()`/`confirm()`）：

1. **色彩令牌体系（高对比度 WCAG AAA 级可读性）**：
   - 画布底色：`--vellum: #F5F6F8`（冷调绘图纸灰白），主台账纸面 `--sheet: #FFFFFF`，凹槽控件区 `--slate-well: #EAECEF`，实测终端专享暗色块 `--terminal-bg: #12161F`（仅用于探针脚本与真实 `stdout` 回执）。
   - 文字墨色：主墨色 `--ink: #111622`，次级正文 `--ink-secondary: #465063`。
   - 功能语义印章色（克制点缀）：焦点交互钴蓝 `--cobalt: #1E40AF`、全票通过与实测验真翠青 `--verdigris: #0F766E`、粗略共识靛青 `--indigo-seal: #4338CA`、补丁阻断与帕累托分歧琥珀棕 `--amber-oxide: #B45309`、反讨好守卫红牌拦截暗绯红 `--crimson-guard: #991B1B`。
2. **字体排印与行宽控制**：
   - 议题大标题与章节标题使用衬线体 `'Newsreader', 'Noto Serif SC', Georgia, serif`（字重克制，禁止把标题里某一个词单独标斜体或改彩色）。
   - 界面控件、矩阵与正文使用无衬线 `'Plus Jakarta Sans', 'Noto Sans SC', system-ui, sans-serif`，阅读正文宽度严格限制在 `72ch` 以内。
   - 代码补丁、终端输出、Token 账本与版本号使用等宽体 `'JetBrains Mono', ui-monospace, monospace`。
3. **唯一视觉记忆锚点（Hero Centerpiece）**：
   - 页面首屏核心是一个不对称双栏台账：左侧为可点击联动的 **「参会席位 × 轮次签字演进矩阵」**（每个单元格直观呈现 `盲写立论` / `BLOCK` / `DISSENT` / `DEADLOCK` / `APPROVE` 及右上角红底 `审` 字反讨好拦截角标，点击任意单元格自动切换并平滑滚动定位到该席位当轮的完整选票卡片）；右侧为内联响应式 `<svg>` 绘制的 **「未决硬伤衰减与赞成票收敛折线图」**。
   - 若终局为 `PARETO_FORK`，在矩阵正下方显著展开一张双栏并排的 **「帕累托路线实测对决与一键拍板卡」**，清晰列出两派代表模型、探针实测数据对照、接受的代价与量化反转阈值，点击「采纳此路线导出」即刻切换终稿并弹出页面底部轻量 Toast 提示。
4. **四大主工作区视图（Tab 无刷新切换 + 移动端自适应布局）**：
   - **视图 1：逐轮博弈与反讨好审计流** — 左侧轮次时间轴与席位筛选器，右侧选票详情流（展示盲审代号、反讨好拦截重审前后记录、硬伤列表、强制 Patch、立场反转证据锚点块、残余边界风险块）；顶栏提供「切换模型盲审视角（隐藏真实模型名）」与「仅看阻断补丁与守卫拦截」两个实时过滤开关。
   - **视图 2：隔离沙箱实测探针实验室** — 展示触发轮次、待检验假设、暗色终端窗口中的真实执行命令与 `stdout`、量化指标横向对比条，以及 **`GPT-6.2 Sol` 出具的探针源码反作弊验真印章**（可展开查看探针原始基准代码）。
   - **视图 3：演进草案逐版 Diff 审阅器** — 支持任意相邻版本（`v1 → v2`、`v2 → v3`）行级增删高亮对比与执笔官修订说明。
   - **视图 4：终版共识方案（ADR 格式）与配额缓存账本** — 左侧渲染结构化终版文档（含一键复制 Markdown 与下载静态离线报告按钮），右侧展示各席位 `input_tokens`、`cached_tokens`（热缓存命中率百分比）与 `output_tokens` 明细账单，以及侧滑抽屉式的「发起新审议 / 预设切换 / 中转站通道配置面板」。
5. **双模式单文件同构设计**：同一个 `war_room.html` 既能在 `http://127.0.0.1:7860` 下通过 `EventSource` 实时流式刷新，又能在导出静态文件时把完整 `trace` 注入 `<script id="council-static-payload" type="application/json">`，双击本地 HTML 或在手机浏览器打开时自动进入离线完整回放模式（同时保留右上角「导入任意 `council_trace.json`」功能）。

## 8. 开发执行步骤与验收标准（请自主推进直至全部通过）

请按以下顺序稳步完成工程实现与自检，不要跳过任何测试环节：

1. **阶段一：脚手架与核心数据契约实现**
   - 使用 `uv init` 或手动编写标准 `pyproject.toml`，建立完整 `src/council/` 目录与虚拟环境。
   - 实现 `schemas.py`、`config.py`、`storage.py`（含 WSL2 `/mnt/*` 检测与 WAL `checkpoint(TRUNCATE)`）及 `process_utils.py`。
2. **阶段二：三通道 Provider 与核心收敛状态机实现**
   - 实现 `cli_agy.py`（严格检查 `-p` 置尾、`--add-dir`、无 `--verbose`、`--conversation` 续接）、`cli_codex.py`（严格检查 `--sandbox read-only` 与 `resume -m` 显式带模型名）和 `http_openai.py`。
   - 实现 `guard.py`（四重反讨好校验 + `240K` 水位线）、`probe.py`（`git worktree --detach` 隔离执行 + `Sol` 反作弊审计）与 `orchestrator.py`（四态选票、两轮零增量证据僵局检测、反缝合怪统稿、三种收敛终态与法定人数保护）。
3. **阶段三：FastAPI SSE 后端、高审美 `war_room.html` 前端与 CLI 入口**
   - 完成 `server.py`、`ui/war_room.html` 与 `cli.py`（实现 `council run`、`council ui`、`council doctor`、`council demo`、`council install-skill`）。
   - 在 `council demo` 中内置真实执行的本地 Python SQLite WAL vs JSONL 文件锁多线程并发基准测试，确保零外部 API 依赖也能一键跑通探针并生成真实的静态 `war_room.html` 演示报告。
4. **阶段四：编写并跑通全套自动化测试（硬性门禁）**
   - 在 `tests/` 下编写不少于 6 个测试模块，覆盖：
     1. `agy` 与 `codex` 各轮次生成的精确 `argv` 参数顺序与 JSON/JSONL 流解析测试（模拟 CLI 可执行桩脚本）；
     2. `SycophancyGuard` 拦截敷衍赞成票、拦截无证据锚点的立场反转及重审放行测试；
     3. `probe.py` 在临时 Git 仓库上创建分离工作树跑测试、结束后工作树干净清理且主分支 `git status` 零污染测试，以及 `Sol` 识别硬编码作弊探针并打回重跑测试；
     4. `orchestrator.py` 三种完整收敛轨迹端到端状态转移测试（`UNANIMOUS` 全票收敛、`ROUGH_CONSENSUS` 保留异议收敛、`PARETO_FORK` 连续两轮权重死锁自动双轨封板及一键切换主分支测试）；
     5. `storage.py` 唯一键幂等重入、法定人数不足挂起恢复与 WAL 截断归档测试；
     6. FastAPI `TestClient` 测试（`/api/config` 密钥脱敏校验、SSE 事件流序列完整性、导出的静态 `war_room.html` 脚本标签完整性与零明文密钥泄漏检查）。
   - 运行 `uv run pytest -v`，修复所有失败项直至 100% 通过。
   - 运行 `uv run council demo --out-dir ./demo_verify` 与 `uv run council doctor`，核实 CLI 命令与生成的静态报告文件工作正常，随后清理临时目录 `demo_verify`。
5. **阶段五：文档收尾与 Git 仓库初始化**
   - 编写详尽清晰的中文 `README.md`（附快速上手命令、三档预设适用场景、`~/.council/providers.toml` 与 `~/.codex/config.toml` 配置模板）。
   - 执行 `git status` 与敏感信息扫描，确认无任何临时数据库、缓存或密钥文件残留，执行 `git init` 并完成结构清晰的初始提交，使仓库处于随时可执行 `git remote add` / `gh repo create --push` 上库的状态。
