# Vermes 取长 Backlog 方案清单（三件待签收）

> 日期 2026-11-17。本文只出方案与判定，不改产品代码、不建取长分支。
> 三件均为 P1 级候选，是否立项由董董签收。每件给「真实价值 / 现状 file:line / 改动面 / 风险 / 可量化验收 / 建议」。

---

## 先纠正上一轮的两处不准确表述

1. **「cache_write_by_ttl = 效率比分母失真（5m/1h 被压成一桶）」——不准确。**
   Vermes 定价表是**单一** `cache_write_cost_per_million`（`agent/usage_pricing.py:60-61`、`agent/models_dev.py:92-93`），根本没有 5m/1h 分档计价，所以不存在「计价失真」。
   上游 `4a89bc6c02` 拆 tier 的真实用途是 **cache 过期时钟**（per-session prompt-cache clock），不是计价。

2. **「Critic 未接线」——不准确。**
   `CriticJudge` 已实现且已接线（`agent/conversation_loop.py:1596-1603`，critic 走 LLM 法官打分）。
   真正没接的是「best-of-N 的**候选选择**用 critic/verifier 信号」，而非 critic 打分本身。

---

## 方案 A：prompt-cache clock 工程（cache_write_by_ttl 是其中一环）

**真实价值**：把压缩调度器 Guard 4 的 cache-warm 窗口从「静态值 + 延迟/streak 猜」升级为「响应实证 tier 的精确过期时钟」。
- 现状：`resolve_cache_window(provider)` 是**静态**窗口（`agent/compression_scheduler.py:629`）；`CacheObserver`（`:114`）上一轮已用 `cache_read_tokens` 硬证据判「这轮命中」，但「窗口多长」仍是静态 `resolve_cache_window` + streak 动态伸缩，不读响应里实证的 write tier。
- 上游：响应返回 `cache_creation.ephemeral_5m/1h_input_tokens`（Anthropic）/ `cache_write_tokens_details.ttl_30m/12h_tokens`（OpenAI），据此算「这个 session 的 cache 何时过期」。
- 收益：避免「cache 还 warm 时误压缩（浪费命中）」和「已过期时不敢压缩（浪费 context）」——两条都直接打「执行质量效率比」。

**改动面**（大工程，需拆，不一把上）：
| 子项 | 内容 | 规模 |
|---|---|---|
| A1 | `normalize_usage` 保留 `cache_write_by_ttl`（数据不丢） | 小（但无消费者＝空壳，须随 A2 一起） |
| A2 | 新增 `prompt_cache_clock` 模块 + `sessions` 表加列（DB 迁移，持久化 clock） | 大 |
| A3 | `ProviderProfile.prompt_cache_max_ttl` + `prompt_caching.route_ttl_ceilings` 配置（route ceiling） | 中 |
| A4 | `/context` 用户面「Prompt cache: warm until HH:MM」 | 中 |

**风险**：中高 —— DB 迁移（`sessions` 表加列）+ 多 route handler + 配置层。

**可量化验收**：契约测试覆盖 tier 解析、时钟过期计算、route ceiling clamp；实跑观察 cache 命中率（`cache_read_tokens` 占比）是否随「不再误压缩 warm 窗口」上升。

**建议**：作为独立 P1 工程立项，**不要当小刀硬上**。最小第一步是 A1+A2 一起（保留 tier 字段同时接上时钟消费者，避免空壳）。若暂不立项，明确承认「继续用静态窗口 + 硬证据判命中」，这是诚实的现状而非欠账。

---

## 方案 B：Critic 接 best-of-N 候选选择

**真实价值**：N 次并行尝试后，用 critic 打分**选最优**，而不是「返回第一个非失败候选」。
- 现状：`harness/test_time_compute.py:131-133` 原文明写「wiring the verifier signal into selection is P2's job」——best-of-N 的选择器现在只做「排除 ❌ 失败候选 → 返回第一个」，**不消费** critic/verifier 信号。
- `agent/conversation_loop.py:1596-1603` 的 `CriticJudge` 打分链路已在（作为 `_ttc.judge == "critic"` 路径），但它的产出没回喂给候选选择。

**改动面**：`harness/test_time_compute.py` 的 `judge()` 候选选择逻辑 + `conversation_loop.py` 候选选择段。

**风险**：中 —— 落在 `conversation_loop.py`（5026 行大函数）的候选选择段，与 A2 CompactionEngine 解耦（turn/step/stream Services 拆分）存在改动面重叠，宜先定顺序。

**可量化验收**：契约测试证明「critic 打分最高者胜出」而非「第一个合格者胜出」；若接入 verifier 信号，用已有 `harness/outcome_verifier.py` 的 R 级验证结果作为选择输入。

**建议**：与 A2 CompactionEngine 解耦的候选选择段**合并立项**，避免在同一个大函数上做两轮冲突改动。

---

## 方案 C：统一 user 主键（跨对话长期记忆的硬前置）

**真实价值**：兑现 Alma 的「跨对话长期记忆」卖点——多端、多会话、多账号的记忆连续性。
- 现状：`agent/memory_fabric.py:203` 的 `memories` 表只有 `scope`（渠道）无 `user_id`；`:342` 索引 `ON memories(source, pointer, scope)`；`recall()`（`:527`）/`index_note()`（`:407`）均无 user 维度。已复搜确认全文件 `user_id`/`owner_id` 零命中。
- 迁移参照：`agent/memory_migration.py` 已存在（现有迁移框架，可复用）。

**改动面**：
| 子项 | 内容 |
|---|---|
| C1 | `memories` 表加 `user_id` 列 + 迁移脚本（参照 `memory_migration.py`） |
| C2 | `recall()` / `index_note()` 加 user 参数，召回按 user 过滤/加权 |
| C3 | **产品口径**：user 从哪来（桌面单用户=常量？多端账号=登录态？）——这是关键决策，代码之外 |

**风险**：中 —— DB 迁移 + 产品口径未定。

**可量化验收**：迁移后，同一 user 跨 scope/跨会话能召回其历史记忆；不同 user 互相隔离。

**建议**：C1/C2 是纯技术增量可先做；**C3 必须先定口径**（否则 user_id 列填什么都不知道）。与之前 Person 层审计的「user 主键欠账」是同一个，这次是把它落到 memory_fabric 的正式表。

---

## 决策清单（请签收）

| # | 决策 | 选项 |
|---|---|---|
| D1 | 方案 A（prompt-cache clock）是否立项 | 立项（A1+A2 起步）/ 明确承认静态窗口现状、暂不立项 |
| D2 | 方案 B（Critic best-of-N）是否立项 | 立项（与 A2 解耦合并）/ 暂缓 |
| D3 | 方案 C（user 主键）口径 | 先定「user 从哪来」再谈迁移 |
| D4 | 四条未 merge 分支处置 | 逐条审计后合 main 攒 2.5.5 / 各自留着（周扫已因 ref 修复未合入而空转，见下） |

## 附：四条未 merge 分支现状（供 D4 参考）

| 分支 | commit | 内容 | 性质 |
|---|---|---|---|
| `fix/upstream-intake-ledger-dedupe` | `d6955adbd0` | 巡检台账去重 + ref 新鲜度修复 | 治理侧（**周扫空转的根因**，未合入则巡检继续扫 9 月老提交） |
| `chore/ecosystem-radar` | `06542a7dfd` | 生态雷达口径 + 三源/Alma 报告 + 周扫产物 ignore | 文档/机制 |
| `fix/llm-token-metrics` | `4986c64cb1` | token 计数器接线（效率比分母） | P0 度量 |
| `feat/cache-observer-token-evidence` | `e87c2078d1` | CacheObserver 用响应硬证据判命中 | 用户可见（性能） |
| `feat/memory-recall-query-rewrite` | `6492a2aba4` | 记忆查询改写 + 相似度阈值（Alma 取长） | 用户可见（性能） |
