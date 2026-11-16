# Vermes 生态雷达（ECOSYSTEM_WATCH）

> 立规：2026-11-15，董董指令「Vermes 要继续跟进市面上与开源社区 agent 更新情况，
> 继续取长补短，提高竞争力、拓展性能、以及执行质量效率比」。
> 同日「小唯暂停即可」，大V 为唯一活跃主线。本文档落在 `docs/vermes/`（own 区），
> 不产生 follow 区契约税。

## 1. 为什么要单独立这一套

原有「跟进」只有 `UPSTREAM_SYNC.md` + `scripts/upstream_watch.py` 一条血缘线：
`upstream` 与 `upstream2` 两个 remote 都指向 `NousResearch/hermes-agent.git`。
它能回答「上游改了什么、我欠多少契约税」，回答不了「市面上别的 agent 做了什么、
我该学谁」。两者不能混：

| | 血缘追踪（upstream_watch） | 生态雷达（本文件） |
|---|---|---|
| 源 | 单个 fork 上游 | 多个外部项目 / 协议 / 榜单 |
| 驱动 | git log + 路径分区 ZONES | 官方 release / changelog / docs + 检索 |
| 产出 | 契约税、安全候选、§7c 登记 | 候选清单、可移植性判定、P0–P3 队列 |
| 频率 | 每日（脚本） | 每周（自动化） |
| 自动改码 | 否 | 否 |

**与 §7c 的边界（硬规则）**：`docs/DISTRIBUTION_MANIFEST.md` §7c
`TAKEALONG_LEDGER` 的字段是「上游 commit」，且 `upstream_watch.py` 会解析
`<!--TAKEALONG_LEDGER:START-->`…`END-->` 标记块内的 hash 做去重（2026-11-09 的
L-042 修复）。生态候选没有上游 commit hash，**不得写进 §7c**——塞进去会污染
去重语义，把「已判定」误扣到无关 commit。生态候选的采纳/拒绝/暂缓只记在周报状态列；
真正落地时按项目既有流程走：建分支 → 改码 + 契约测试 + mutation 齿检测 →
同文件全量复测 → 本地提交。确属上游取长的才登记 §7c；自有改进记工作日志。

## 2. 三层分工

1. **每日血缘**：`scripts/upstream_watch.py intake` + `boundary`。2026-11-15 起
   intake 自动从候选 ref 取 committer 时间最新者，不再盲信僵死的本地 `main`。
2. **每周生态**：自动化「Vermes 生态雷达周扫」，按本文件口径产出
   `reports/ecosystem-radar-YYYYMMDD.md`，并汇总当日上游血缘 delta。
3. **采纳落地**：董董签收 → `feat/` 或 `fix/` 分支 → 契约测试 + mutation 齿检测
   → 同文件全量复测 → 本地提交（不 merge、不 push）。

## 3. 源清单（按证据优先级，不预置空壳）

| 级别 | 源 | 说明 |
|---|---|---|
| **A★** | `NousResearch/hermes-agent` | **董董 2026-11-16 点名优先**。fork 同源，MIT，代码可评估/可搬运（走 §7c 台账）；由血缘追踪覆盖，周报只汇总 delta |
| **A★** | `deepseek-ai/deepseek-harness`（dsh） | **董董 2026-11-16 点名优先**。MIT，everything-is-a-plugin + Cordis；**机制借鉴，代码不可直搬**（Node/Cordis 栈 ≠ Python） |
| **A★** | WorkBuddy（本机宿主） | **董董 2026-11-16 点名优先**。同机、可实地审计；核心实现不可见，只审计可见纪律/配置/skill 约定；**注意存在 Vermes 反向领先的项**（见专项报告） |
| A | MCP 规范 SEP、官方 SDK changelog | 协议层变化影响注册与技能分发 |
| B | Claude Code、OpenAI Codex CLI、Cline、OpenHands、Aider、SWE-agent | 编码 / 通用 agent 的产品与执行机制 |
| B | LangChain / LangGraph、CrewAI、MS Agent Framework、Dify、Letta、Strands | 框架层压缩 / 路由 / eval / 记忆 |
| C | 官方 benchmark（SWE-bench Verified、Terminal-Bench、tau2-Bench）与厂商 eval 博客 | 只作参考；harness / 题集版本不同，分数不可横比 |
| D | 周报 / 聚合站（如 W.ai global-ai-agent-weekly） | 只作线索，必须回溯到一手 release 才进主表 |

新项目按实际检索结果加入；查不到就不写，不为了表格好看编条目。

> **A★ 三源专项**：`reports/ecosystem-focus-20261116.md`（2026-11-16）。三源的取长边界不同：Hermes 可搬代码并登记 §7c；DeepSeek harness / WorkBuddy 只能借鉴机制，**其候选一律不写 §7c**（外部项目无上游 commit hash，会污染 upstream_watch 的标记块去重）。

## 4. 三维度判定口径

- **竞争力**：用户可见能力、交互形态、生态位（技能 / 插件市场、subagent、hooks、
  checkpoint / rewind、plan mode、多端会话收敛）
- **性能**：延迟、并发、上下文压缩、缓存命中、启动、索引与内存、流式
- **执行质量效率比**：单位成功率消耗的 token / 时间 / 重试 / 人工介入。相关机制包括
  eval loop、verifier / critic、self-correction、compaction、工具路由与按需加载、
  并行工具调用、预算与降级、outcome verification

每条候选必须回答三件事：**借鉴什么、落在哪个模块（file:line）、怎么验收（可量化
pass/fail）**。缺落点或缺验收口径的只记「线索」，不进 P0–P3。

## 5. 证据等级（写进周报每条）

- **一手**：官方 release / changelog / 官方文档 / 规范仓库 merge 记录，带日期与 URL
- **二手**：聚合周报、媒体转述，标「二手」，必须能回溯到一手链接
- **未证实**：查不到确切日期或无一手来源 → 单列第 2 节，不进主表、不当决策依据

厂商自报的性能数字（成本对比、成功率、tok/s）一律标「厂商自报 / 未第三方复现」，
只作目标参考，不作 Vermes 的验收基线。

## 6. 状态机

`候选 → 评估中 → 采纳 / 拒绝 / 暂缓`。每条带首次发现日期、来源、维度、可移植性
（高 / 中 / 低）、落点、验收。拒绝与暂缓也要留行，防止重复考古（与 §7c 同一纪律）。

## 7. 周报模板

```
# Vermes 生态雷达 · YYYY-MM-DD
## 0. 本期结论（3 行内）
## 1. 主表：项目 | 日期/版本 | 机制 | 维度 | 来源 URL | 证据等级 | 可移植性 | 状态
## 2. 日期未证实 / 二手未回溯（单列，不作决策依据）
## 3. 与本地家底交叉比对：已有 / 缺失 / 需升级（带 file:line）
## 4. P0–P3 队列：借鉴什么 | 落点 | 验收 | 是否需签收
## 5. 上游血缘 delta（引用当日 upstream-intent 报告）
```

## 8. 相关文件与命令

- 口径：本文件
- 血缘：`UPSTREAM_SYNC.md`、`scripts/upstream_watch.py`、
  `docs/DISTRIBUTION_MANIFEST.md` §7b / §7c
- 周报：`reports/ecosystem-radar-*.md`（首期 `reports/ecosystem-radar-20261115.md`）
- 上游镜像：`~/.hermes/hermes-agent`（`origin/main` 为最新上游线）

```bash
# 血缘巡检（--fetch 让镜像保鲜；不带 --fetch 也能自动取仓库内最新 ref）
python3 scripts/upstream_watch.py intake \
  --since v2026.9.14 --max 500 \
  --upstream-repo ~/.hermes/hermes-agent --fetch
```

## 9. 2026-11-15 首期发现的三处地基缺陷

1. **跟进源只有一个**：见第 1 节，已由本文件 + 周扫自动化补上。
2. **上游巡检在空转**：镜像 `main` 停在 2026-09-19、`origin/main` 已到 2026-11-08，
   intake 却扫 `v2026.9.14..HEAD`，每天重复输出 9 月老提交。已修
   （`fix/upstream-intake-ledger-dedupe` 分支 `d6955adbd0`）；实跑 head 前进到
   `5691c9fa47 @ 2026-11-08`，候选出现 11-04~11-08 提交。
3. **效率比没有分母**：`agent/metrics.py:145` `record_llm_call()` 生产零调用、
   `agent/raw_event.py:180-195` `raw_events` 无 token 列、turn 事件只有
   `approx_tokens` 估算。session 级累计虽有（`agent/conversation_loop.py:2210-2220`），
   但无法跨会话聚合、无法按工具归因，A/B 验收无从谈起。P0 修复见
   `fix/llm-token-metrics` 分支。
