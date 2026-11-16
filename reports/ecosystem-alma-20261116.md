# Alma 热点核查 + Vermes 家底对照（2026-11-16）

> 起因：董董转发公众号《国产 Harness 黑马冲进全球横评前三》（智猩猩 AI，2026-11-15），问"这个 agent 火爆了"。
> 本报告是**热点核查 + 对照判断**，不是取长立项：不改产品代码、不写 §7c、不建分支。
> 三源（Hermes / DeepSeek Harness / WorkBuddy）此前已由 `ecosystem-focus-20261116.md` 覆盖；Alma 是新候选。

## 0. 一句话结论

**Alma 确实火，但"冲进前三"是过时快照；其四层设计 Vermes 三层已有甚至更细，真正可取的只有一条半——记忆查询改写 + 相似度阈值（半条）和统一 user 主键（一条，需产品签收）。** 本体闭源，只能当产品形态参照，不能读码取长。

## 1. 事实核查（纠正三处失真）

| 说法 | 核查结果 | 来源等级 |
|---|---|---|
| "全球横评第三名" | **11-11 中途快照**（72.7%）；**11-15 终榜落到第 6**（59.7%），cost/pass 第 13（$1.22） | 一手榜单 `frontierharness.org`（官网动态渲染抓不到数字）+ 两篇独立二手（Pandaily 英文 / 另一公众号终榜截图）一致 |
| "比 Claude Code 便宜 16%" | 快照口径 $0.80 vs $0.94；终榜口径 $0.731 vs $0.915（约 20%）。都是**同批开源模型**（GLM/DeepSeek/Kimi/Muse），闭源模型不在评估内 | 同上 |
| "开源 agent" | **本体闭源**（官网下载安装包，无公开仓库）；开源的只有 `yetone/alma-relay`（MIT，中继服务，~536 stars，11-08 v1.4.0） | WebFetch `yetone/alma-relay` 抓取失败但三个独立 star 站交叉一致；本体仓库零命中 |

**榜单三盆冷水**（End 文章自带，值得记）：① 全开源模型，Alma 赢的是"套了 Claude Code 框架的开源模型"，非闭源 Claude；② 成本优势未逐层归因（Tool Model vs 记忆检索各占多少没拆）；③ 聚合榜掩盖分模型差异（Alma + DeepSeek-V4.1-Flash 仅 62.5%，该模型组第 10）。

**意外信号**：这份榜单把董董 11-16 点名的三源也排了名——Hermes Agent 59.9%（第 10）、DeepSeek Harness 四个配置 55~57%（第 9/14/15/17）。说明"取长"方向选的不是最顶端，但都在中游同场，框架层差距（50.6%~61.9%，11.3pp）确实是真实红利，不是-model红利。

## 2. Vermes 家底对照（file:line 实证，已复搜关键否定项）

| Alma 机制 | Vermes 对应物 | 状态 | 判定 |
|---|---|---|---|
| Tool Model 分离 | `agent/auxiliary_client.py:30,276` 全任务槽 + `service_credentials.py`/`llm_concurrency.py` 接线 | ✅ 已有 | **比 Alma 细**：按压缩/视觉/标题/curator 分槽，非单一 tool model |
| Embedding 长期记忆 | `agent/hybrid_retriever.py:1-18,614` embedding+Jaccard+recency+FTS5 兜底 | ✅ 已有 | 混合检索，比纯向量稳 |
| **AI 重写查询** | `agent/` 全目录零命中（仅 `vermes_cli/scholarforge/rag.py:208` 论文 RAG 有） | ❌ 缺失 | **可取**：召回前用 auxiliary 轻量模型改写查询 |
| **相似度阈值** | `hybrid_retriever.py:614` 只有 top_k/rerank blend，无硬阈值 | ❌ 缺失 | **可取**：低相关命中污染上下文 |
| **统一 user 主键** | `memory_fabric.py:203-216` memories 表只有 `scope`（channel），无 user_id | ⚠️ 部分 | **真缺**：跨对话/多端仍是 scope-keyed（与此前 Person 层审计一致） |
| Herdr 多 Agent 统一面板 | `tools/delegate_tool.py:142-236` + `mixture_of_agents_tool.py` + `kanban_swarm.py` | ✅ 编排已有 | 无"聚合 Claude Code/Codex/Pi 到一界面"前端（ACP 是接入侧） |
| Working/Done/Needs You | `vermes_cli/kanban_db.py:97` 九态（含 blocked/review） | ⚠️ 部分 | 有近似态，无统一"需你介入"视图 |
| 手机远程批准 | `gateway/slash_handlers/capability_handlers.py:261` `/approve`/`/deny` 经 IM；`ApprovalDialog.vue` 四档授权 | ✅ 已有 | 走 30+ IM 渠道，比 Alma 单一手机路径广 |
| 中继端到端加密 | 无 relay 中继；加密均平台侧（如 `wecom_crypto.py`） | ❌ 缺失 | 本地优先架构下**非必需**，与 Alma 远程场景目标不同 |
| 专业团队预设 | `vermes_cli/research_swarm.py:107-151` 研究型角色预设 | ⚠️ 部分 | 无 Designer/Developer/Planner 通用预设 |

## 3. 三源对照下真正值得取的（按 ROI）

1. **记忆查询改写 + 相似度阈值**（P2，纯增量、可独立验收）：`agent/memory_recall.py:181,506` 现在靠 `_extract_keywords` + 固定 top_k。在 `memory_fabric.recall()` 前复用 `auxiliary_client` 做查询改写，`hybrid_retriever.py:614` 加可配阈值。正好接上 11-16 刚补的"效率比分母"——减少无效召回=省 token。
2. **统一 user 主键**（P1 但需产品签收，DB 迁移）：`memory_fabric.py:203` 加 user 维度（参照 `memory_migration.py`）。这是兑现"跨对话长期记忆"的地基，也是此前 Person 层反复提到的欠账。
3. **统一 Needs You 视图**（P2，前端聚合）：`kanban_db.py:97` 的 blocked/review 未暴露为"需你介入"看板。基于 `ApprovalDialog.vue` + `/approve` 卡片做聚合，比抄 Alma 的 Herdr 界面更省。

**明确不取**：Tool Model 分离（Vermes 更细）、Embedding 记忆（Vermes 混合检索更稳）、手机中继 E2E（本地优先架构目标不同）、闭源本体（无码可读）。

## 4. 待董董签收

- 是否把 **user 主键**（#2）提上 P1 排期？涉及 DB 迁移 + 产品口径（scope → user），是架构决策点，不自动选。
- 是否立项 **#1 查询改写 + 阈值**（纯增量，风险低）？
- 本报告为热点核查，**未建分支、未改码、未写 §7c**；周扫自动化已生成 `reports/ecosystem-radar-20261116.md`（未跟踪），未纳入本次。

## 5. 复现命令

- 榜单：`WebFetch https://frontierharness.org`（动态页，数字取两篇独立二手交叉）；`WebFetch https://www.besthub.dev/articles/alma-...`。
- 本体开源状态：`WebFetch https://github.com/yetone/alma`（fetch failed）+ star 站交叉（alma-relay MIT，本体零命中）。
- 家底：`grep` 工具搜 `agent/`（rewrite_query/user_id/min_score 零命中）；`agent/memory_fabric.py:203-216` 表结构。
