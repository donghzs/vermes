# Vermes harness 取长：从「三杠杆」到可执行决策（经双向审计修订）

> 日期 2026-11-17。本文是**机制设计**，不是上游代码取长，不进 §7c，走 D 决策队列。
> 版本说明：初稿由 WorkBuddy 调研产出，经 Hermes 逐条核证后修订——三篇论文均真，但初稿有 **6 处数字/结论放大 + 2 处代码锚点错误**，已全部订正。订正依据逐条列于本文，便于复核。
> 本文只出判定与方案，不改产品代码。是否立项、第一刀打哪个、默认 on/off 由董董签收。

---

## 一、先纠正初稿的框架错误（最重要）

初稿结论「harness 对 pass rate 的影响在噪声内 → 顶部不靠能力 → P0 是唯一被证明能改 pass rate 的机制」——**合成错了**。根因：把两篇测**不同对象**的论文混成一张票。

| 论文 | 测的对象 | 结论 | 能外推到哪 |
|---|---|---|---|
| 2610.04433 What Does a Harness Buy? | **固定生产 harness 之间**（Claude Code / mini-SWE / OpenCode，同一模型） | pass rate 差异落在**重跑噪声**内；成本最多差 3x | 「换/调现成 harness 的 prompt/schema/上下文」主要买成本，不是能力 |
| 2611.07461 HEELO | **按任务组装的原语库**（同一 backbone） | Dev-Primitives 37.3%→55.5%，真提升 | 「组装式能力库」才是能力杠杆 |
| 2610.06191 Judged Useless | **停止决策**（7 个 agent，失败源场景） | 只有 harness 强制「连续 5 次判定无用必须回答」才让停止跟随证据 | 硬停止规则改的是**何时停**，指标是 failing-source success，**不是通用 pass rate** |

**正确合成**：
- 固定 harness 的调参（prompt / schema / 上下文管理）→ 收益**小于测量分辨率**，主要买成本；
- 组装式能力库（primitive + resident expert + verify-revise-admit）→ 才是**能力**主战场；
- 硬停止规则 → 改「何时停」，在失败源场景提成功率并省 token。

三者不冲突，但**不能用 P0（省钱/防失控）的收益去论证「能力提升」**。

---

## 二、初稿六处必须修正（否则是错票）

| # | 初稿表述 | 订正 | 依据 |
|---|---|---|---|
| 1 | 「Shandong 大学」 | **删**。arXiv 摘要页无机构信息，仅两位作者 Yangze Liu / Zhongyi Han | 若要写机构，须核 PDF 首页 |
| 2 | 「492 任务 / 8032 trials」 | **分两个池写**：447 任务 + 2 模型；45 任务硬子集 + 5 模型。分辨率：447 只能分辨 5 分，45 只有一半概率抓到 13 分 | 摘要；初稿的「8032 trials」属正文数字，摘要无 → 标待核 |
| 3 | 「96–99% cache hit」 | **待核实**（正文数字，摘要无） | 未读正文不得当论据 |
| 4 | 「25,519 个工具原语」 | 摘要只写**八个 primitive families**。若引 25,519，须注明来自正文 102 页；否则改「多族原语库」 | 2611.07461 摘要 |
| 5 | 「调 prompt、加 schema、改上下文管理，对做对率几乎没用」 | 改为「**固定 harness 之间的调优收益小于测量分辨率，主要买的是成本**」。原句是过度外推 | 2610.04433 只测三个固定 harness 在 SWE-bench Verified |
| 6 | 「P0 是唯一被论文证明能改 pass rate 的机制」 | **指标错位**。论文 3 指标是 failing-source success；论文 1 说 harness 对 pass rate 在噪声内。P0 卖点是**省 token + 防失控 + 失败源成功率** | 同上两篇 |

---

## 三、代码锚点复核（四对两错，均已复搜）

**对（4）**：
- `trust_gate.py:34` default（观测期，行为与 2.4.x 一致）/ strict ✓
- `scripts/eval_gate.py` 默认 warn-only，`--strict` 才 exit 1 ✓
- `.github/workflows/ci-quality-gate.yml` `continue-on-error: true` → CI 不阻断 ✓
- `tests/eval/golden/scholarforge.golden.json` 4 例（一个文件四例）✓

**错（2）——初稿写错，已订正**：
- ❌ `_recent_tool_verify`「收集了但白扔」→ **真相**：`outcome_verifier.py:81/89/93` 收集 → `conversation_loop.py:1165` 每回合重置 → `:1615-1620` 作为 `recent_tool_verify` 传给 `sample_best_of_n`，由 CriticJudge 读。**不是白扔，是只喂了 Critic 选候选、没喂停止决策**；且 best-of-N 默认 `enabled=False`，默认整条路不走。P0 是**加一个消费者**，不是捡废料。
- ❌ `circuit_breaker.py:78-79 fail-open` → **行号错、性质反**。`:12-13` 明写 deliberately soft（tool 仍跑一次，避免误杀已恢复工具），hard block 留 v2；`:42-43` 明写 v1 只支持 `skip_retry`，未来才有 `block`；`:78-79` 是**配置默认值**（enabled=True / skip_retry），fail-open 在 `:91/:98/:126`。P0 若要硬 block，须按「故意软」的设计意图实现，**不能把遇错就杀当改进**。

**待核实（2）**：
- 「CLI-Anything 258 命令 / mfgcad 12 工具」——无计数锚点（长期笔记记 258，本轮未核源码计数）。
- 「323 工具 / 34 prompt processor / A1 首字 5.2s」——`reports/`、`docs/` 全无锚点；长期笔记记「273 个工具」，与 323 不一致。见第六节。

---

## 四、四刀重新排序（按杠杆，不按「P 编号大小」）

| 刀 | 定位 | Vermes 家底 | 要做的事 | 验收指标（**不用 pass rate**） |
|---|---|---|---|---|
| **P-pre · preamble 精简** | **第 1 步，用户可感知**（实测后新增） | 实测 cli/telegram 注入 26 工具 / 47,173 chars ≈ 14.7k tokens；system prompt 39–45k chars ≈ 12–14k tokens；**合计 2.7–3.0 万 tokens/次** | 按 route 分级注入（语音/轻任务只带高频工具）+ 裁 system prompt；**不改语义** | 首字延迟、每次成本、做对率不变 |
| **P0 · dead-tool stop gate** | 省钱 + 防失控，**排第 2 步**（实测阈值 5 零触发，改 3） | 信号已在（`_recent_tool_verify`），只差停止决策这个消费者；无硬 block（circuit_breaker 故意软）；**无「judged useless」语义信号，只有 exit_code/error** | 连续 N 次「判定无用」→ 强制停/换策略。阈值 **3 不是 5**（实测 151 会话最长连续 4，≥5 零触发）；触发条件必须是**「连续判定无用」，不是「连续报错」** | 每任务 token、死工具调用次数 |
| **P1 · 最小 eval** | P2 的前置，**不建议完全不管** | 4 例 ScholarForge、warn-only、CI 不阻断 | 4 → 15–20 例通用 agent 任务 + 几条「已知失败」 | 只抓回归 / 粗粒度退化；**15–45 例只能抓 13 分级效应，不得宣称小增益** |
| **P2 · 组装式能力库** | **主战场**（不是「最大的 P2」，是能力杠杆本身） | CLI-Anything / mfgcad / scholarforge 是散件；procedural memory 有雏形；无 verify→追溯→修订→入库闭环 | 选 2–3 个任务族做成 primitive，补闭环。**不追 25,519 个原语** | 1–2 个月项目；同 backbone 任务族成功率（需 P1 撑） |
| **P3 · 递归改 harness (RSI)** | **本轮否决** | 北星 reflection 飞轮改记忆/技能，不改 harness 本身 | —— | 自改 harness + 无 eval = 不可控行为变更，违反「行为变更要签收」。待 P1 基线就位后再议 |

---

## 五、顺序修订（按「用户可感知」重排，2026-11-18 实测后）

原「P0 第一刀」的顺序要改——**实测证明 P0 的论文原阈值在我方流量里一次都不触发**（见第六节）。用户能真切感知的只有两件：**preamble 成本/延迟** 和 **P2 能力库**。

| 步 | 做什么 | 周期 | 验收 | 改不改行为 |
|---|---|---|---|---|
| **第 0 步** | 真实调用里记录四个数：preamble 组成 / cache 命中 / 工具失败客观标记 / 每 turn token | 已落地（2026-11-18） | 两周后拿到自己的成本曲线 | 否 |
| **第 1 步** | 裁 preamble：system prompt + 工具 schema；按 route 分级注入（语音/轻任务只带高频工具）。**不改语义** | 立刻见效 | 首字延迟、每次成本、**做对率不变** | 否（纯瘦身） |
| **第 2 步** | P0 dead-tool stop gate，**阈值改 3（不是 5）**，触发条件必须是「连续判定无用」 | 周计 | 每任务 token、死工具调用次数 | 是（需签收） |
| **第 3 步** | P2 组装式能力库：选 2–3 个真实任务族 | 月计 | 任务族成功率（需 P1 撑） | 是 |
| 贯穿 | P1 最小 eval：4 → 15–20 例 | 与第 0 步同步搭 | 只抓 13 分级效应 | 否 |

**P3 仍否决**：自改 harness + 无 eval = 不可控，违反「行为变更要签收」。

### 5.1 第 0 步落地说明（2026-11-18，commit `095c04fc7e` + `220fe657f5`）

原计划里写的「连续无用事件（由 agent 自己声明 judged useless）」**做不到且不该做**——让 agent 声明要改 system prompt，那就是行为变更，违反第 0 步「只观测」的前提。所以落地口径改为：**落客观标记，判定留给分析侧**。

实现：`turn_observations` 表（`vermes_state.SCHEMA_SQL`，幂等 IF NOT EXISTS）+ `agent/turn_observation.py`，在 `emit_turn_metrics_event` 里、turn 计数器清零**之前**写一行。

家底审计结论（此前重复劳动的教训）：

| 观测量 | 审计前的真实状态 |
|---|---|
| token / cache_read | `sessions` 列早就有，历史真值（feishu 8.28M input / 96.35M cache_read），但近 14 天真实会话全 0 |
| 每 turn token + 粗算成本 | `route_ledger` 表早已存在，有 record/list/端点，但只有 web 路径落账 |
| **preamble 组成** | **完全无记录** ← 第 1 步唯一的缺口 |
| 工具失败 | `messages` 表可事后算，但无客观标记落库，口径脆弱 |

本次只补三处真缺口，不重建已有表：

1. **preamble 组成**：`system_prompt_chars` / `tool_count` / `tool_schema_chars`，直接读 `agent._cached_system_prompt` 与 `agent.tools`（当前真正会注入的那份，不重建请求）。
2. **turn 级 token**：`prompt_tokens` / `completion_tokens` / `cache_read_tokens` / `cache_write_tokens` / `api_calls`，取自 turn 内累计（清零前读取）。
3. **工具失败客观标记**：`tool_error_field` / `tool_nonzero_exit` / `tool_empty_output` + `tool_fail_streak_max`（严格口径）。**不落「是否失败」的判定**——2026-11-17 的实测里，同一个库用「content 含 error」跑出 run=12、用 exit_code 语义跑出 run=4，落判定就是把当时的错误口径焊死。

开关：`VERMES_TURN_OBS=0` 可关（默认开）。失败一律 fail-open，不阻断 turn。

### 5.2 两周后怎么读这批数据

```sql
-- ① preamble 基线（第 1 步裁之前的对照）——chars→tokens 按 3.2 粗估
SELECT source, model, COUNT(*) AS turns,
       ROUND(AVG(system_prompt_chars))  AS sp_chars,
       ROUND(AVG(tool_count))           AS tools,
       ROUND(AVG(tool_schema_chars))    AS schema_chars,
       ROUND(AVG((system_prompt_chars + tool_schema_chars) / 3.2)) AS est_preamble_tokens
FROM turn_observations
WHERE ts > strftime('%s','now','-14 days')
GROUP BY source, model ORDER BY turns DESC;

-- ② cache 命中率（每 turn 口径，与 sessions 的会话累计互补）
SELECT source,
       SUM(prompt_tokens) AS prompt_tok, SUM(cache_read_tokens) AS cache_tok,
       ROUND(100.0 * SUM(cache_read_tokens) / NULLIF(SUM(prompt_tokens), 0), 1) AS hit_pct
FROM turn_observations WHERE ts > strftime('%s','now','-14 days') GROUP BY source;

-- ③ 工具失败分布（第 2 步阈值 3 的依据）
SELECT source,
       SUM(tool_calls)          AS calls,
       SUM(tool_error_field)    AS err_field,
       SUM(tool_nonzero_exit)   AS nonzero_exit,
       SUM(tool_empty_output)   AS empty_out,
       MAX(tool_fail_streak_max) AS worst_streak,
       SUM(tool_fail_streak_max >= 3) AS turns_with_streak3plus
FROM turn_observations WHERE ts > strftime('%s','now','-14 days') GROUP BY source;

-- ④ 每 turn token（成本代理指标；美元价目表不覆盖 agnes-3.0-flash，别硬算钱）
SELECT source, ROUND(AVG(prompt_tokens + completion_tokens)) AS tok_per_turn,
       ROUND(AVG(api_calls), 2) AS api_per_turn, ROUND(AVG(api_latency_ms)) AS avg_latency_ms
FROM turn_observations WHERE ts > strftime('%s','now','-14 days') GROUP BY source;
```

读数据时的两条纪律：

- **`estimated_cost_usd` 恒 0 不是 bug**：价目表不覆盖 `agnes-3.0-flash`，`estimate_usage_cost` 返回 `amount=None`。两周内用 tokens/turn 作成本代理，别拿 0 当"免费"。
- **分辨率有限**：样本量小时只能抓大效应（frontierharness 那篇的教训：447 任务才能分辨 5 分）。两周内不要用这批数据宣称「提升 x%」。


---

## 六、实测证据（2026-11-18 亲自复现，非转述）

来源 `~/.vermes/state.db`（141MB，只读），复现 Hermes 的实测。

### 6.1 死工具循环 —— 阈值 5 是死代码，已确认

| 指标 | 我的实测 | Hermes | 判定 |
|---|---|---|---|
| 含工具调用的会话 | **151** | 151 | ✅ 一致 |
| 工具结果消息 | **3,343** | 3,343 | ✅ 一致 |
| 失败（仅 exit_code/error 非零） | 325（9.7%） | 410（12.3%） | 口径差异 |
| 失败（含空输出） | 369（11.0%） | — | — |
| 连续 ≥3 失败会话 | **1（0.7%）**／含空输出 **3（2.0%）** | 9（6.0%） | 口径差异（Hermes 更宽） |
| **连续 ≥5 失败会话** | **0** | 0 | ✅ **论文原阈值零触发** |
| **最长连续失败 run** | 3（仅失败）／**4**（含空输出） | 4 | ✅ 一致 |

**失败语义不存在（Hermes 对，我实证被坑一次）**：我第一版口径把 `{"output":"done","exit_code":0,"error":null}` 判成失败，跑出假的最长 run=12；改为解析 `exit_code` + `exit_code_meaning`（`"No matches found (not an error)"`）后才降到 3–4。**preamble 的 ROI 前提「先造出 judged-useless 信号」成立。**

### 6.2 preamble 体积 —— 实测（用户真正感知的杠杆）

按 `_get_platform_tools(config, platform)` 真实路径复现：

| 平台 | 启用 toolset | 注入工具数 | schema chars | 估算 tokens |
|---|---|---|---|---|
| **cli / telegram** | 19 | **26** | **47,173** | **~14,741** |
| feishu | 21 | 31 | 50,342 | ~15,731 |
| web | 28 | 32 | 53,648 | ~16,764 |

Hermes 报 25 个工具 / 46,927 chars ≈ 14,665 tokens——与 cli/telegram 的 **26 / 47,173 几乎完全吻合**（差 1 个，版本差异）。**它是对的；我上一轮说「94 个工具」是没传 `enabled_toolsets` 的全量误测（94 含 50 个 blender 插件工具）。**

system prompt 实测（sessions 表）：39,235–44,916 chars ≈ 12,000–14,000 tokens。

**合计每次请求 preamble ≈ 2.7–3.0 万 tokens**，而用户消息可能只有几个字符（Hermes 抽样的那条只有 4 字符）。这是首字延迟 + API 账单的直接来源，BYOK 用户是自己的钱。

**真实渠道分布（补 Hermes 未提）**：telegram 499 会话但仅 1 次工具调用；**feishu 42 会话 / 1,913 次工具调用（最多）**；web 35 / 585；curator 97 / 485（后台反思，非用户对话）；qqbot 8 / 342。→ 裁 preamble 的主战场是 **feishu + web**。

**顺带发现配置问题**：`platform_toolsets.web` 显式列了 28 个 toolset，含默认本该关闭的 `moa`/`video`/`video_gen`/`x_search`/`yuanbao`/`google_meet`/`cadir`。check_fn 过滤后实际注入 32 个，但配置本身已「全开」状态——分级注入有现成抓手。

### 6.3 模型口径更正

Hermes 说 deepseek-flash；实际主用 **agnes-3.0-flash（137/170 会话）**，deepseek-v4-flash 仅 16。它拆的是某一份特定 dump。

---

## 七、方法与协作备注

- 撞车前提已失效：核证时 pid 89120 不存在、无 pytest 进程、工作树干净、main 在 `a74de29008`（Hermes 的提醒基于更早的快照）。
- 报告只落文档，不碰 harness/ 与 agent/；实现由董董决定交给哪一方，或等测试结束后开独立 worktree。
- 这是机制设计，不进 §7c 取长台账，走 D 决策队列。
