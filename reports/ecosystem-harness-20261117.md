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
| **P0 · dead-tool stop gate** | 省钱 + 防失控，**第一刀** | 信号已在（`_recent_tool_verify`），只差停止决策这个消费者；无硬 block（circuit_breaker 故意软） | 连续 N 次「判定无用」→ 强制停/换策略。触发条件必须是**「连续判定无用」，不是「连续报错」**（`:12-13` 原始意图：别误杀 pip install / 构建 / 回测） | 每任务 token、死工具调用次数 |
| **P1 · 最小 eval** | P2 的前置，**不建议完全不管** | 4 例 ScholarForge、warn-only、CI 不阻断 | 4 → 15–20 例通用 agent 任务 + 几条「已知失败」 | 只抓回归 / 粗粒度退化；**15–45 例只能抓 13 分级效应，不得宣称小增益** |
| **P2 · 组装式能力库** | **主战场**（不是「最大的 P2」，是能力杠杆本身） | CLI-Anything / mfgcad / scholarforge 是散件；procedural memory 有雏形；无 verify→追溯→修订→入库闭环 | 选 2–3 个任务族做成 primitive，补闭环。**不追 25,519 个原语** | 1–2 个月项目；同 backbone 任务族成功率（需 P1 撑） |
| **P3 · 递归改 harness (RSI)** | **本轮否决** | 北星 reflection 飞轮改记忆/技能，不改 harness 本身 | —— | 自改 harness + 无 eval = 不可控行为变更，违反「行为变更要签收」。待 P1 基线就位后再议 |

---

## 五、三处决策点（请签收）

1. **第一刀**：Hermes 与我一致建议 **P0 dead-tool stop gate**（以周计）；若目标直接锁「更能办事」则跳 P2（以月计，必须配 P1 最小 eval）。
2. **默认状态**：**opt-in + observe 命中率**，与 TrustGate 的 default 模式一致——先跑两周看「连续 5 次无用」闸在真实流量的触发率，再定默认。
3. **P1**：采纳最小 eval（15–20 例），但明确分辨率边界，不冒充精确度量。

---

## 六、一条「最值钱但地基待核」的方向

论文 1 的成本结论：3x 差距**由第一次调用的 preamble（system prompt + tool schema）决定，按步数放大**。方向推论是——**裁 preamble / 分级工具集，同时降 token 成本和首字延迟，比 P0 更快见效且不需要新机制**。

⚠️ 但该推论在本项目里的三个支撑数字（323 工具、34 prompt processor、A1 首字 5.2s）**均无锚点、且工具数与长期笔记（273）冲突**。落地前第一步必须是**实测**：数一次当前注入的 tool schema token 数与真实首字延迟，再决定要不要立这一刀。**不得拿未核数字当论据立项。**

---

## 七、方法与协作备注

- 撞车前提已失效：核证时 pid 89120 不存在、无 pytest 进程、工作树干净、main 在 `a74de29008`（Hermes 的提醒基于更早的快照）。
- 报告只落文档，不碰 harness/ 与 agent/；实现由董董决定交给哪一方，或等测试结束后开独立 worktree。
- 这是机制设计，不进 §7c 取长台账，走 D 决策队列。
