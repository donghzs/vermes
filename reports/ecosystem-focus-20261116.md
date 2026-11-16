# Vermes 三源专项取长报告 · Hermes / DeepSeek Harness / WorkBuddy（2026-11-16）

> 董董 2026-11-16 点名："取长 Hermes、DeepSeek harness 以及 WorkBuddy 呀！"
> 本报告只做取证 + 判定 + 落点，不把生态候选写进 §7c（见 `docs/vermes/ECOSYSTEM_WATCH.md`）。

## 0. 本期结论（3 行）

1. **三源性质不同，取长边界必须分开**：Hermes 是 MIT 血缘、代码可搬（走 §7c）；DeepSeek Harness 是 MIT 但 Node/Cordis 栈，**只借机制不搬代码**；WorkBuddy 核心不可见，只审计可见纪律，且**有一项 Vermes 反向领先**。
2. **本期真落地 1 刀**（Hermes 取长）：`feat/cache-observer-token-evidence` @ `e87c2078d1` —— CacheObserver 从「延迟猜命中」升级为「响应 cache_read_tokens 硬证据优先」，7 条契约测 + 双 mutation 齿验证，73 全绿。
3. **最值钱的不是抄功能，是补口径**：三源交叉暴露 Vermes 一个共同短板——**执行质量/效率比的分母不准**（token 度量上一轮刚补、cache 窗口本轮补），P1 应继续补 per-session cache clock 与按工具归因，而不是急着抄 UI。

---

## 1. Hermes（MIT 血缘，可搬代码）

### 1.1 取证（一手，本地镜像 `~/.hermes/hermes-agent`）

上游 `v0.23.0`（2026-11-05）之后到 11-15，`origin/main` 有 **10601 commits**（含 merge 与历史分支合入），11-14~11-15 高度集中在两个族：

| 族 | 代表 commit | 机制 | 维度 |
|---|---|---|---|
| **prompt-cache clock** | `4a89bc6c02`（11-15） | 每会话一个 cache 时钟；从**响应实证**读写入 tier（Anthropic `cache_creation.ephemeral_5m/1h_input_tokens`、OpenAI `ttl_30m/12h`），`normalize_usage` 保留 `cache_write_by_ttl`；route 切换/轮换/压缩即失效；`/context` 显示 warm/expired/unknown | 效率比 ★★★ |
| 同上 follow-up | `08e08386f9`/`e612fbedc6`/`58886fc81e`/`453d6b9fb2`/`270d6dfd08`/`4162ecf11f`（11-15） | resume 回退收口、profile ceiling keyword-only、worker clock generation、saved-route 检查、usage receipt 盖章、prune/micro-compaction 使时钟失效 | 效率比 ★★★ |
| **approval/shell 安全** | `94f991f473`~`5dc14e15ba`（11-13~15，40+ commits） | 命令-position 锚定、wrapper/heredoc 解包、glob 去引号、写商店/凭据树前弹审批、churn 极高 | 竞争力 ★ |

### 1.2 与 Vermes 家底交叉比对（file:line 实证）

| 上游机制 | Vermes 现状 | 判定 |
|---|---|---|
| 响应实证 cache tier | `agent/compression_scheduler.py:114` `CacheObserver` 原仅用**延迟比**猜命中（turn1 基线 → ≤70% 猜 hit / >115% 猜 miss），网络抖动即误判 | **缺失 → 本轮已补**（见 §4） |
| `normalize_usage` 保留 `cache_write_by_ttl` | `agent/usage_pricing.py:700-757` 把 Anthropic 5m/1h 写入、OpenAI 30m/12h 写入压成单一 `cache_write_tokens` | **缺失，P1**（需扩 dataclass + DB schema，单独立项） |
| route TTL ceiling 作为数据（`ProviderProfile.prompt_cache_max_ttl`） | `agent/compression_scheduler.py` 有 `PROVIDER_CACHE_WINDOWS` 静态表 + `resolve_cache_window()`，但无「网关实际上限」概念 | **部分有，P2** |
| approval shell 安全 40+ commits | Vermes §7c 已有 L-002/L-004/L-006/L-020 家族（file_safety / approval 锁 / unattended / 归因），但**未跟** 11-13~15 这批（churn 40+，且多为 EKKO 系安全细节） | **有意暂缓**（churn 高，等稳定；不追新写入口） |

### 1.3 本轮已落地（`feat/cache-observer-token-evidence` @ `e87c2078d1`，未 merge/push）

- `TurnMetrics` 新增 `cache_read_tokens: Optional[int]`：**仅正数**为权威命中；0/None 无法区分「真没命中」与「provider 不报」→ 一律回退延迟推断（详见测试 `TestZeroIsNotConfirmedMiss`）
- `CacheObserver.record_turn` 证据优先；`conversation_loop` 累加 `_turn_cache_read_tokens` → `metrics_events` 读取并清零 → `TurnMetrics` → observer 的完整接线
- 契约 7 条；双 mutation 齿（断接线→1 红、断证据优先级→4 红）；相关全量 73 passed
- **诚实边界**：只取「用响应硬证据判命中」，**未取** per-session clock 持久化 / route TTL ceiling / `/context` 显示

---

## 2. DeepSeek Harness（MIT，机制借鉴，代码不可直搬）

### 2.1 取证（一手 URL，2026-11-16 实核）

- 仓库：`https://github.com/deepseek-ai/deepseek-harness`（`dsh`），README 原文 "DeepSeek Harness (`dsh`) is an open-source agent harness developed by DeepSeek AI. It is built on an **everything-is-a-plugin** architecture and powered by Cordis"，License: **MIT**，最新可见提交 **2026-11-13**，`0.2.2-rc.3` 处于 developer preview（README 明确 "THERE WILL BE COMPATIBILITY-BREAKING CHANGES"）。
- 社区/媒体对其机制的报道（如「append-only session journal」「PTC 程序化工具调用省 token」「确定性 session eval + grade card」「并行 rollout + LLM verifier 择优」，Terminal-Bench 2.1 = 87.9）**均为二手转述、未逐条回溯到一手 release 文件**，本报告标 ⚠️ **不得作为决策依据**，仅列线索。

### 2.2 可借鉴点与 Vermes 家底

| dsh 机制（证据等级） | Vermes 对应物（file:line） | 判定 |
|---|---|---|
| everything-is-a-plugin / Cordis 组合模型（一手 README，MIT） | `vermes_cli/plugins.py` + `tools/registry.py` 双注册；插件目录 `plugins/` | **同构，非缺失**。Vermes 已有可插拔垂直模块（mfgcad/scholarforge…），不必照搬 Cordis |
| 程序化工具调用 PTC（⚠️ 二手） | `tools/code_execution_tool.py`（frozen 解释器解析，L-013）；`harness/test_time_compute.py` | **部分有**：代码执行工具在，但「工具调用编排留代码里、只回结果」的 PTC 语义未形成一等公民 → P2 观察 |
| 确定性 session eval + grade card（⚠️ 二手） | `harness/outcome_verifier.py`（工具级）+ `harness/critic_judge.py`（任务级） | **工具级领先、任务级未接线**：见 §3.2 |
| 并行 rollout + verifier 择优（⚠️ 二手） | `harness/test_time_compute.py:131-133` 原文明写 best-of-N 选择是 P2 的活；`critic_judge.py` 已实现但未接到选择路径 | **缺失接线，P1**（把已有 Critic 接到选择，比抄 dsh 更省） |

> **取证纪律**：dsh 的 Node/Cordis 栈与 Vermes Python 栈不同，且处于 breaking-change preview。任何「dsh 做了 X」的二手话术，必须先回溯到其仓库一手文件才进 P 队列。

---

## 3. WorkBuddy（本机宿主，只审计可见面）

### 3.1 取证（本机可见）

- skill root：`/Users/dongzusheng/.workbuddy/skills/`（实测含 `vermes-*` 六个 + `audit-completion-report` 等）
- automation 备份：`/Users/dongzusheng/.workbuddy/automation-backups/automation-1785542481473.json`（实测存在，3107 字节）——其 prompt 写明「judged==500/500 → 汇报并 `automation_update status=PAUSED` 自停；否则 stalled（>15min 无进展/进程 NO）→ 自动救活」的**任务级自愈闭环**
- 约束：WorkBuddy 的 outcome verifier / critic **核心实现不可见**（闭源宿主），只能从 skill 纪律与配置侧面取证，不臆测其内部。

### 3.2 ⭐ 一项 Vermes 反向领先（必须如实写，不能当成「取长」）

WorkBuddy 的 `audit-completion-report` skill 是**流程纪律**（要求 trust-but-verify、commit 链核实、不建立在截断输出上），而 Vermes 已有**可执行代码层**：

- `harness/outcome_verifier.py:1-25`：P0-A 通用 verifier，R1「is_error 不可信」/ R2 独立闸门 / R3 验证器自身也要被验证 / R4 fail-open / R5 名称钉死；已接进 `agent/tool_executor.py:859/1494`
- `harness/critic_judge.py:1-30`：P2 任务级 Critic（混合选优：确定性硬闸 + LLM rubric 法官），已实现但**仅部分接线**（`agent/conversation_loop.py:1600` 有消费，`harness/test_time_compute.py:131-133` 原文明写 best-of-N 选择未接）
- 结论：**工具结果验证层 Vermes 领先**，可反向输出（这正是 dsh「verifier 择优」缺的那一环）；**任务级选择接线**是 Vermes 自己的欠账，不是 WorkBuddy 的长处。

### 3.3 可借鉴（纪律/配置层，非代码）

| WorkBuddy 机制 | Vermes 现状 | 判定 |
|---|---|---|
| automation prompt 内置「完成即自停 / stalled 自愈」闭环 | `cron/scheduler.py:1805` 有 hung-API/stuck-tool 超时处理，但无「任务自我判定完成并自停」的 agentic 闭环 | **可借鉴，P2**（写进 cron 任务模板，非内核改动） |
| skill 的 frontmatter + 触发词约定（SKILL.md） | `skills/` + `optional-skills/` + Skillhub，`AGENTS.md` 有说明；各 agent skill root 分散（见 `docs/AGENT_SKILLS_INDEX.md`） | **同构**，已登记 |
| 三层记忆（cloud profile / user MEMORY.md / workspace 日志） | Vermes 有 MEMORY.md + 每日日志 + consolidate.py 跨会话回路，但**无用户级 cloud profile 层** | **维度差异**（桌面本地优先，不强求云层） |

---

## 4. 统一 P0–P3 队列（跨三源，按 ROI 排序）

| 优先级 | 项 | 来源 | Vermes 落点 | 验收 | 需签收 |
|---|---|---|---|---|---|
| **P0 ✅ 已落地** | 响应硬证据替代延迟猜 cache 命中 | Hermes `4a89bc6c02` | `agent/compression_scheduler.py` + `metrics_events.py` + `conversation_loop.py` | 7 契约测 + 双 mutation 齿 + 73 全绿 | 已落地（分支待审） |
| **P1** | `normalize_usage` 保留 cache_write_by_ttl（5m/1h、30m/12h 不压扁） | Hermes `4a89bc6c02` | `agent/usage_pricing.py:700-757` CanonicalUsage 扩字段 | 真实响应样本：1h 写入不被当成 5m；成本不失真；契约测 + mutation | **是**（扩 dataclass，波及 __add__/DB） |
| **P1** | 任务级 Critic 接到 best-of-N 选择路径 | Vermes 自身欠账（dsh 侧面印证价值） | `agent/conversation_loop.py:1600` + `harness/test_time_compute.py:131-133` | A/B 都编造→返回 (0, unverifiable)，不调 LLM、不选最好编造；中断不卡死 | **是**（改执行路径） |
| **P1** | 效率比分母落地：token 计数接线 | 上一轮生态雷达 P0 | `fix/llm-token-metrics` @ `4986c64cb1`（已落分支） | 47 passed + mutation 1 红 | 待 merge 签收 |
| **P2** | per-session cache clock 持久化 + `/context` warm/expired 显示 | Hermes `4a89bc6c02` 全套 | 需 DB schema + 前端状态，另立 feat | 会话恢复后时钟正确、route 切换即 unknown | **是**（架构） |
| **P2** | automation 完成自停 / stalled 自愈模板 | WorkBuddy automation 备份 | `cron/` 任务模板 + 文档 | 定时评测类任务完成后自动 PAUSED，不空转 | 否（模板级） |
| **P2** | PTC「工具编排留代码、只回结果」 | dsh（⚠️ 二手线索） | `tools/code_execution_tool.py` + `harness/test_time_compute.py` | 需先回溯 dsh 一手文件，否则不做 | **是**（先取证） |
| **P3** | approval shell 安全 40+ commits | Hermes 11-13~15 | `tools/approval.py` | churn 高，等稳定窗口再评估；不追新写入口 | 否（暂缓） |

---

## 5. 待董董签收的决策点

1. **§7c 编号**：当前 main 最新 L-041，`L-042` 在 `fix/upstream-intake-ledger-dedupe` 未 merge。cache 证据这一刀**未登记 §7c**（属 Vermes 自有 + 取长混合，且 feat 分支未 merge）——merge 顺序确定后统一补号，避免撞号。
2. **P1 两项是否立刻开工**：`cache_write_by_ttl`（分母准确性）与 `Critic 接 best-of-N`（执行质量）——都要改生产路径/dataclass，按纪律先签收。
3. **三条未 merge 分支的处置**：`fix/upstream-intake-ledger-dedupe`(2 commits)、`chore/ecosystem-radar`(本报告所在)、`fix/llm-token-metrics`、`feat/cache-observer-token-evidence` —— 是逐条审计后合 main 攒 2.5.5，还是继续各自留着？
4. **周扫源清单已更新为 A★ 三源优先**（`docs/vermes/ECOSYSTEM_WATCH.md`），确认是否符合预期。

---

## 6. 证据与复现

- Hermes 上游：`git -C ~/.hermes/hermes-agent show 4a89bc6c02 --stat`；`git log v0.23.0..origin/main --format='%h %ad %s'`。
- DeepSeek Harness：`WebFetch https://github.com/deepseek-ai/deepseek-harness`（2026-11-16 实核 README/License/日期）；二手机制报道一律未采信进决策。
- WorkBuddy：`ls /Users/dongzusheng/.workbuddy/skills/`；`grep 'judged\|PAUSED\|stalled' ~/.workbuddy/automation-backups/*.json`；Vermes 侧 `harness/outcome_verifier.py:1-25`、`agent/tool_executor.py:859/1494`、`harness/critic_judge.py:1-30`。
- 本轮取长验证：`TMPDIR=/tmp .venv/bin/python -m pytest -o addopts='' tests/agent/test_cache_observer_token_evidence.py tests/agent/test_compression_scheduler.py tests/agent/test_metrics.py tests/agent/test_turn_metrics_event_contract.py tests/agent/test_record_turn_metrics_contract.py -q` → 73 passed。
