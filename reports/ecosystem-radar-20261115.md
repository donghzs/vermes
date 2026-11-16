# Vermes 生态雷达 · 2026-11-15（首期）

> 口径见 `docs/vermes/ECOSYSTEM_WATCH.md`。检索日期 2026-11-14/15。
> 维度：竞＝竞争力 / 性＝性能 / Q＝执行质量效率比。
> 本期只出清单与判定，**未改任何产品代码、未登记 §7c、未提交采纳**。

## 0. 本期结论

1. 现有「跟进」不是范围窄的问题，而是**地基空转**：唯一的上游血缘线在反复扫
   2026-09-19 的僵死分支，近 7 周更新零覆盖；已修（`d6955adbd0`）。
2. 「执行质量效率比」目前**没有分母**：token 计数器生产零数据源、逐工具事件无
   token 列，任何提升都无法量化验收；本轮 P0 补接线。
3. 社区 2026 下半年最值得学的不是新功能，而是**执行面的收敛**：idle compaction、
   plugin eval / skill 上下文成本、工具返回瘦身、成本治理与熔断——都直接打在
   Vermes 已有但偏粗的链路上。

## 1. 主表（有日期、有 URL）

| 项目 | 日期/版本 | 机制 | 维度 | 来源 URL | 证据 | 可移植性 | 状态 |
|---|---|---|---|---|---|---|---|
| Hermes Agent | 2026-11-05 / v0.23.0 | 单 gateway 统一多端为「一队列+一历史」；插件目录 1050+ 与 Verified 层；`curator lock` 禁工具改写手改 skill；Group Chat `max_hops=4` 硬截断；付费 MCP 声明单次成本+每聊天累计，超额 YOLO 也询问 | 竞/性/Q | github.com/NousResearch/hermes-agent/releases/tag/v0.23.0 | 一手 | 高（同源） | 候选 |
| Claude Code | 约 10-26~11-04 / 2.1.314、318 | idle compaction：闲置 200K+ token 会话做摘要，prompt cache 过期后下条改用摘要；后台 subagent 3 分钟后把 shell 转后台防缓存失效 | 性 | code.claude.com/docs/en/changelog | 一手 | 高（纯后端调度） | 候选 |
| Claude Code | 2026-09-07~11 / W36-37 | `claude plugin eval` 跑用例打分并对比无插件基线、`eval init` 自动起草 grader；`/skill-doctor` 报每 skill 的上下文成本与使用频次 | Q | code.claude.com/docs/en/whats-new/index | 一手 | 高（可接台账） | 候选 |
| OpenAI DevDay 2026 | 2026-09-29 | Codex 高速档 token 生成最高 8× / 300 tok/s（厂商自报）；CLI 增 `/agents` 多智能体视图、worktree、恢复会话；Decisions API 用有限预定义答案做分类 / 路由 / 选下一步 | 竞/性/Q | openai.com/index/devday-2026-recap | 一手（数字厂商自报） | 中 | 候选 |
| LangChain / Stagehand | 2026-11-03 | code mode：只给 `snapshot`/`run`/`screenshot`，中间变量留代码、只有结果进上下文；页面用 accessibility snapshot 而非整页。自报 WebVoyager 100 题 90% / $1.98 vs Playwright MCP 78% / $26.71，26 轮→10 步、导航 17k→117 字符 | 性/Q | blog.langchain.com/how-we-optimized-browser-use-for-deep-agents | 一手（数字厂商自报、未第三方复现） | 中（需代码沙箱） | 候选 |
| Cline CLI | 09-15 v3.0.62 / 09-17 v4.1.19 | Cline Desktop + Agent Plugins Hub（`~/.agents/plugins` 校验、`plugin-name:skill-name`、MCP 免配置）；压缩触发改用 provider 上报 token 数 | 竞/性 | W.ai global-ai-agent-weekly 第 16 期（wujiaming88.github.io/2026/09/21） | 二手（附一手 release 链接） | 中（桌面同构） | 候选 |
| MCP SEP-2640 | 2026-09-13 merged | 定义 `skill://` 资源约定与 `io.modelcontextprotocol/skills` 扩展，用 MCP 原语分发 / 发现 Agent Skills | 竞 | 同上第 16 期 | 二手（待回溯一手 SEP） | 高（对齐注册层） | 候选 |
| Strands Agents (AWS) | 2026-09-15 | 按 session id 自动复用 OpenAI prompt-cache keys、BM25 检索、上下文策略预设 | 性 | 同上第 16 期 | 二手 | 中（绑 OpenAI，与 model-agnostic 冲突） | 候选 |
| Salesforce Agent Fabric | 2026-11-01 | Agent Evals 部署前自动出题、生产中对 agents / LLMs / MCP servers 持续评测，不达标触发 Kill Switch；FinOps / Model Wallet GA | Q | salesforce.com/in/news/stories/agent-fabric-catch-failures-control-ai-costs | 一手 | 中（eval + 熔断可搬） | 候选 |

**其他已验证（线索，未进主表）**：OpenHands v1.19/1.20（09-16/17）profile 级
MCP / 密钥作用域；Dify 09 月 agent 版本回滚与导出；LangGraph 1.2.18（10-26）
快照频率 1000→100；CrewAI 1.15.31-33 与 MS Agent Framework 1.24.0 的
`AgentTriggeredCompaction`；Codex 0.166（10-29/30）resume / fork 保留
reasoning-token 记账防过早 compaction；Glean v568 额度 75% / 90% 降级；
Perplexity Computer / Teammates（11-06）。生态位变化：Roo Code 归档、
AutoGen 转 maintenance 迁 MS Agent Framework、Aider 停顿。

## 2. 日期未证实 / 二手未回溯（不作决策依据）

- Surge AI harness：thinking medium→xhigh +11.3 分，harness 增量仅 2~3 分，
  8× 成本无统计显著提升——周报未给单日发布日。
- Google Agent Substrate 1.0「<500ms / 10×」、Replit microVM「~500ms / 96.1%」——
  未给确切发布日。
- Roo Code Arena / Plan Mode、CoSA 35.02%→58.45% 等自评数字。
- benchmark 聚合站（benchlm.ai 更新至 11-04：SWE-bench Verified 榜首 96%、
  Terminal-Bench 2.0 GPT-5.5 82%）：当前 release 已到 TB 4.0，题集与资源变更
  导致分数不可比；第三方聚合非官方新结果。窗口内 τ-bench / SWE-bench / OSWorld
  未查到带日期的官方一手突破。

## 3. 与本地家底交叉比对（file:line 为真源）

| 能力 | Vermes 现状 | 判定 |
|---|---|---|
| 上下文压缩 | 双触发已接线：`agent/conversation_loop.py:993,1008,1081,1097`；调度常量 `agent/compression_scheduler.py:75,88,134-136`；阈值硬编码 `agent/context_compressor.py:609,647-650` | **已有但需升级**：缺 idle compaction 与按 cache 窗口差异化 |
| token / 成本观测 | session 级累计已有 `agent/conversation_loop.py:2210-2220`；但 `record_llm_call()` `agent/metrics.py:145-156` 生产零调用（仅 `tests/agent/test_metrics.py` 5 处），`raw_events` 无 token 列 `agent/raw_event.py:180-195`，turn 事件只有 `approx_tokens` `agent/metrics_events.py:40`；`scripts/eval_gate.py:2-12` 为离线 warn-only | **缺失**：跨会话聚合、按工具归因、在线 eval 全无 → 效率比无分母 |
| 工具 / 技能选择 | 两套注册最终归并一个 registry（`tools/registry.py:58-75`、`vermes_cli/plugins.py:397-411`）；约 73 处 register 全量 definitions `model_tools.py:294-302,376-430`；245 技能全量注入零降级 `SKILLS_INDEX_OPTIMIZATION_SPEC_2026-09-20.md:14-19` | **缺失**：按任务路由 / 按需加载，直接推高 input token |
| 结果校验 / 自纠错 | 结果级警告回注已接线且 fail-open：`agent/tool_executor.py:643-646,655-656`、`harness/result_validator.py:9,69`、`harness/outcome_verifier.py:39-41`；任务级 Critic 未接默认选择 `harness/test_time_compute.py:131-133`（原文「wiring the verifier signal into selection is P2's job」） | **已有但未闭环**：verifier 信号不进入选择 |
| 并行 / 缓存 / 预算 | 并行工具批 `agent/tool_executor.py:753,1702-1740`；prompt caching `agent/anthropic_adapter.py:768,1469-1474`；三层字符预算 `tools/budget_config.py:23-61` | **已有**：不需优先投入 |
| 前端执行反馈 | SSE 流式 / 分步进度 / 取消 `frontend/src/services/chat-transport.js:48-50,171,231`；checkpoint 仅展示与快照重建 `:176-178,205-209`，无用户触发回退 | **已有但需升级** |
| 插件 / 技能生态 | 运行时技能库 245 个（`docs/DISTRIBUTION_MANIFEST.md` 红线清单） | **缺失**：无市场 / 校验 / 成本元数据 / `skill://` 分发 |
| 跟进机制 | `UPSTREAM_SYNC.md:13-14` 两 remote 同一上游；`scripts/upstream_watch.py` 单血缘线 | **本轮已补**：生态雷达 + ref 新鲜度修复 |

## 4. P0–P3 队列

### P0（本轮已动，无需签收）

| 项 | 借鉴 / 内容 | 落点 | 验收 | 状态 |
|---|---|---|---|---|
| P0-1 上游 ref 新鲜度 | 自有缺陷修复：巡检不再盲信僵死本地 main | `scripts/upstream_watch.py` | 75 passed；mutation 固定回 HEAD → 3 红；实跑 head `5691c9fa47 @ 2026-11-08` | 已提交 `d6955adbd0` |
| P0-2 效率比分母 | `record_llm_call` 接线到两条 `normalize_usage` 链路 | `agent/conversation_loop.py:2189`、`run_agent.py:1830`、`agent/metrics_events.py` | 契约测 + 同源全量 + mutation 齿检测 | 本轮 `fix/llm-token-metrics` |
| P0-3 多源跟进机制 | 口径文档 + 周扫自动化 + 首期报告 | `docs/vermes/ECOSYSTEM_WATCH.md`、本报告 | 周报可复现、候选有状态可追溯 | 本轮 `chore/ecosystem-radar` |

### P1（需签收，改动面大）

| 项 | 借鉴 | 落点 | 验收 |
|---|---|---|---|
| 上游基线 / 冻结锚口径 | 修 ref 后 `--max 500` 取区间内最新 500 条，`v2026.9.14` 不再是取样瓶颈；是否推进冻结锚 `888bf8a344` 需定 | `UPSTREAM_SYNC.md`、`scripts/upstream_watch.py` `FREEZE_REF` | 契约税起点重算、boundary 报告无新增未登记税 |
| `raw_events` 加 token 列（schema 变更） | 让每次工具调用可归因 input/output/cache token | `agent/raw_event.py:180-195` + 写入链 `agent/tool_executor.py:624`、`agent/evolution_manager.py:758` | 迁移脚本 + 老数据兼容 + 按工具聚合查询可用 |
| 技能 / 工具按需注入 | 对标 Stagehand code mode 与 Cline 插件作用域 | `model_tools.py:294-302`、`SKILLS_INDEX_OPTIMIZATION_SPEC_2026-09-20.md:278-302` | 同一任务 A/B：轮数与 input token 明显下降且成功率不降 |

### P2（可排期，不动架构）

- **idle compaction + cache 保活**：落 `agent/compression_scheduler.py` /
  `agent/conversation_loop.py`；验收＝构造 200K 空闲会话，对比下一条首 token 延迟
  与 input token 相对全量重放的降幅；长跑命令期间 cache 不失效。
- **任务级 Critic 接入选择**：`harness/test_time_compute.py:131-133` 明示的 P2；
  验收＝A/B 跑 N 次，统计成功率、token、耗时，verifier 信号真进入选择。
- **plugin eval / skill 上下文成本台账**：对标 Claude Code `plugin eval` 与
  `/skill-doctor`；验收＝对 1 个 skill 建启用 / 禁用 A/B 用例，台账能列出各 skill
  占用与命中频次。
- **MCP server 持续评测 + Kill Switch**：对标 Salesforce Agent Fabric；
  验收＝注入失败用例触发熔断并留日志。

### P3（观察 / 生态位）

- 前端 checkpoint 用户触发回退（`chat-transport.js:176-178` 目前只展示）。
- 付费工具成本元数据 + 每会话累计 + 超额询问（Hermes v0.23.0，同源高可移植）。
- `skill://` MCP 分发对齐（SEP-2640，先回溯一手规范再判）。
- 多端会话收敛到单 gateway（Hermes v0.23.0）——架构级，须单独立项。

**纪律**：P1 及以后所有「效率比」验收都必须建立在 P0-2 的真实数据上；
没有 token / 耗时 / 成功率基线时只能定性，不许写「提升 X%」。

## 5. 上游血缘 delta（2026-11-15 实跑）

- 修 ref 前：`v2026.9.14..HEAD`，HEAD = `5a0c2fb89e @ 2026-09-19`。
- 修 ref 后：`v2026.9.14..origin/main`，head = `5691c9fa47 @ 2026-11-08`，
  扫描 500 commits，命中安全 / 正确性语义候选 20 条，出现 11-04~11-08 提交。
- 报告：`reports/upstream-intent-20261115-v2026.9.14-max500.md`（gitignore 内，本地产物）。
- 这 20 条尚未逐条人工判定；按既有流程，采纳 / 拒绝都要落到 §7c，避免重复考古。

## 6. 待董董签收

1. 上游冻结锚 / 基线是否推进（影响契约税起点）。
2. `raw_events` schema 是否加 token 列。
3. 技能 / 工具按需路由是否立项（架构改动，最大块的 input token 来源）。
4. 每周生态雷达的频率与源清单是否合适（默认每周一 09:00）。
