"""P3-⑪: L1 语义记忆自动抽取规则引擎。

每轮对话结束扫描最近的用户输入 + 助手最终回复，用正则规则抽取高价值
事实（IP / API Key / 密码 / 偏好声明），自动写入 L1 note 层，无需用户
手动 /remember。

设计原则
--------
- 规则优先、零 LLM：纯正则，确定性、零成本、可审计、可复现。
- fail-open：任何抽取/写入异常都不应影响主对话流程（由调用方兜底）。
- 幂等：每条事实用稳定 pointer（kind + 归一化值哈希）upsert，重复轮次
  不会在 memories 表累积重复行。
- 隐私护栏：密码类凭据默认**脱敏存储**（只留首尾 + 长度 + 上下文提示），
  不把明文口令落本地库。API Key 类凭据**默认不自动落库**（见
  ``EXTRACT_CREDENTIALS``）：自动抽取的 key 会进入召回语料、随 prompt 发给
  模型供应商，而用户并未显式要求持久化；需要 Vermes 记住某个 key 时走显式
  ``/remember``（note 层），不受该开关影响。IP 仍保留原值（非机密，且复用
  价值高）。
- 边界：只抽取"显式结构化事实"，不臆测；误抽概率低，且 L1 可被用户随时
  检视/删除。
"""

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from agent._preference_keywords import (
    ZH_PREFERENCE_TRIGGERS,
    EN_PREFERENCE_TRIGGERS,
)

logger = logging.getLogger(__name__)

# 密码是否脱敏存储（默认 True，安全优先；设为 False 改存明文）
MASK_PASSWORDS: bool = True

# 是否把识别到的 API Key **自动**写入 L1 记忆。
# 默认 False（2026-11-19 调整）：L1 是"自动抽取"，抽到的 key 会进召回语料、
# 随 prompt 发给模型供应商，而用户并没有显式要求持久化；实测线上库已积累
# 多条 l1auto# 来源的凭据记录，且用户删除后下一轮对话又被抽回来（循环）。
# 需要让 Vermes 记住某个 key 时用显式 /remember（走 note 层，不受此开关影响）。
# 置 True 可恢复 P3-⑪ 原始行为（保留原值以便复用）。
EXTRACT_CREDENTIALS: bool = False

# 运行期开关的环境变量名。2026-11-20 审计指出：原先只有模块常量一条路，
# 「临时恢复」等于改源码重新打包，代价与收益不成比例。故补此入口——
# 环境变量优先于常量默认值，二者都只影响「自动抽取」，显式 /remember 不受限。
EXTRACT_CREDENTIALS_ENV = "VERMES_EXTRACT_CREDENTIALS"


def extract_credentials_enabled() -> bool:
    """是否自动抽取 API Key 落库（env 优先，缺省取模块常量）。"""
    raw = os.environ.get(EXTRACT_CREDENTIALS_ENV)
    if raw is None:
        return EXTRACT_CREDENTIALS
    return raw.strip().lower() in ("1", "true", "yes", "on")

# 每条事实在 memories 表的 source（与手动 note 区分，便于检索/清理）
L1_AUTO_SOURCE = "l1_auto"


# ── 规则：正则 ────────────────────────────────────────────────────────────

# IPv4（octet 0-255 由 _valid_ipv4 校验）
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

# API Key：已知前缀 + 通用赋值式（赋值式要求 ≥16 字符避免误抽短词）
_API_KEY_RES: List[re.Pattern] = [
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{20,})\b"),               # OpenAI / 兼容
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),                     # AWS
    re.compile(r"\b(AIza[0-9A-Za-z_\-]{35})\b"),               # Google
    re.compile(r"\b(xox[baprs]-[0-9A-Za-z\-]{10,})\b"),        # Slack
    re.compile(r"\b(ghp_[0-9A-Za-z]{36})\b"),                  # GitHub
    re.compile(r"\b(glpat-[0-9A-Za-z_\-]{20,})\b"),            # GitLab
    re.compile(r"\b(pk_live_[0-9A-Za-z]{20,})\b"),             # Stripe
    re.compile(r"\b(pk_test_[0-9A-Za-z]{20,})\b"),             # Stripe
    re.compile(r"\b([A-Za-z0-9]{32,})\b(?![\w\-])"),           # 长随机串兜底
    # 赋值式：api_key/token/secret/access_key = <值>
    re.compile(
        r"(?:api[_-]?key|apikey|token|secret|access[_-]?key|accesskey)"
        r"[\"'\s:=：]+([A-Za-z0-9_\-\.]{16,})",
        re.IGNORECASE,
    ),
]

# 密码：英文赋值式 password/passwd/pwd = <值>；中文「密码 是/为/: <值>」
_PASSWORD_RES: List[re.Pattern] = [
    re.compile(
        r"(?:password|passwd|pwd)[\"'\s:=：]+([^\s\"']{6,64})",
        re.IGNORECASE,
    ),
    # 中文：密码 + 可选空白 + 可选连接词(是/为/：:) + 可选空白 + 值
    re.compile(
        r"密码[\s]*[是为:：]?[\s]*([^\s\"'，。；：]{6,64})",
    ),
]

# 偏好声明：用户显式表达偏好/习惯/总是/从不 等 + 后续从句
# 触发词来自共享常量 _preference_keywords（与 memory_fabric 推断口径统一，
# 修复"抽到 preference 但 fabric 推断成 reference"的层级矛盾）。
_ZH_PREF_ALT = "|".join(sorted(ZH_PREFERENCE_TRIGGERS))
_EN_PREF_ALT = "|".join(sorted(EN_PREFERENCE_TRIGGERS))
_PREFERENCE_RES: List[re.Pattern] = [
    # 中文：我(们)(更)? + 偏好触发词 + 后续从句
    # (?:更)? 结构性修饰，让"我更喜欢/我更爱"等变体也能命中（非新增硬编码词）
    re.compile(r"(?:我(?:们)?(?:更)?(?:" + _ZH_PREF_ALT + r"))" r"([^。\n；;]{2,60})"),
    # 英文：I + 偏好触发词 + 后续从句
    re.compile(
        r"\b(I\s+(?:" + _EN_PREF_ALT + r"))\b" r"([^.\n]{2,60})",
        re.IGNORECASE,
    ),
]


# ── 数据结构 ──────────────────────────────────────────────────────────────

@dataclass
class L1Fact:
    kind: str                       # ip | api_key | password | preference
    value: str                      # 归一化后用于去重/存储的值（密码可能已脱敏）
    raw_value: str                  # 原始命中值（密码脱敏前）
    snippet: str                    # 命中原文的短片段（用于 recall 上下文）
    pointer_key: str = ""           # 稳定去重键（kind + 值哈希）
    content: str = ""               # 写入 L1 的笔记正文
    lifecycle_tag: str = "reference"

    def __post_init__(self):
        if not self.pointer_key:
            self.pointer_key = hashlib.sha1(
                f"{self.kind}:{self.value}".encode("utf-8")
            ).hexdigest()[:16]


# ── 工具 ──────────────────────────────────────────────────────────────────

def _valid_ipv4(ip: str) -> bool:
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(p) <= 255 for p in parts)
    except ValueError:
        return False


# 反思 evidence 关键词：当密码正则匹配到的"值"包含这些关键词时，说明
# 不是真正的密码值，而是反思系统产生的描述性文本（如"属强时效性事实"）
# 不阻止会导致癌细胞式繁殖（每天 500-1500 条垃圾密码残片）
_REFLECTION_EVIDENCE_KEYWORDS = frozenset({
    "时效", "易变", "凭据", "失效", "过时", "轮换", "脱敏", "矛盾",
    "重复", "冗余", "泛化", "漂移", "强时", "弱时", "衰减", "验证",
    "条目", "记忆", "上下文", "自述", "承认", "注明", "标注",
    "事实", "数据", "信息", "快照", "引用", "存档", "残片",
    "属强", "属典", "本身", "类凭", "随时", "会被", "值是",
    "值可", "值为", "写入", "后此", "及长", "天然", "易被",
    "定期", "更换", "重置", "已脱敏", "已过期", "已失效",
})


def _is_reflection_evidence(captured: str) -> bool:
    """判断密码正则匹配到的文本是否是反思 evidence 描述而非真实密码值。

    规则：如果 captured 包含 ≥2 个反思 evidence 关键词，或 captured 全是
    汉字（真实密码极少全汉字），判定为 evidence 文本，跳过不抽取。
    """
    if not captured:
        return False
    # 全汉字：真实密码极少全是汉字（除非是中文密码短语，但 ≥6 汉字不常见）
    if all('\u4e00' <= ch <= '\u9fff' for ch in captured):
        return True
    # 包含 ≥2 个 evidence 关键词
    hits = sum(1 for kw in _REFLECTION_EVIDENCE_KEYWORDS if kw in captured)
    return hits >= 2


def _mask_secret(secret: str, keep_head: int = 2, keep_tail: int = 1) -> str:
    """脱敏：保留首尾若干字符，中间用 * 替代，并标注长度。"""
    if len(secret) <= keep_head + keep_tail:
        return "*" * max(len(secret), 3)
    head = secret[:keep_head]
    tail = secret[-keep_tail:]
    return f"{head}{'*' * (len(secret) - keep_head - keep_tail)}{tail}"


def _context_hint(snippet: str, window: int = 24) -> str:
    """从命中片段截取前后文提示（去掉值本身，给 L1 笔记一点语境）。"""
    s = snippet.strip()
    return s[:window]


# ── 抽取 ──────────────────────────────────────────────────────────────────

def extract_facts(text: str) -> List[L1Fact]:
    """扫描单段文本，返回抽取到的事实列表（同段内按 pointer_key 去重）。"""
    facts: List[L1Fact] = []
    if not text:
        return facts
    seen: set = set()

    def _add(fact: L1Fact) -> None:
        if fact.pointer_key in seen:
            return
        seen.add(fact.pointer_key)
        facts.append(fact)

    # 1) IP
    for m in _IP_RE.finditer(text):
        ip = m.group(0)
        if not _valid_ipv4(ip):
            continue
        _add(L1Fact(
            kind="ip", value=ip, raw_value=ip, snippet=m.group(0),
            content=f"IP 地址: {ip} （自动抽取自对话，可用于服务定位/白名单）",
            lifecycle_tag="reference",
        ))

    # 2) API Key —— 默认关闭自动落库（见 EXTRACT_CREDENTIALS 说明）
    if extract_credentials_enabled():
        for rx in _API_KEY_RES:
            for m in rx.finditer(text):
                val = m.group(1) if m.groups() and m.group(1) else m.group(0)
                if not val or len(val) < 12:
                    continue
                # 排除纯 IP 段被长随机串兜底误抽
                if _IP_RE.fullmatch(val):
                    continue
                _add(L1Fact(
                    kind="api_key", value=val, raw_value=val, snippet=m.group(0),
                    content=f"API Key: {val} （自动抽取，注意属敏感凭据）",
                    lifecycle_tag="reference",
                ))

    # 3) 密码
    for rx in _PASSWORD_RES:
        for m in rx.finditer(text):
            val = m.group(1)
            if not val or len(val) < 6:
                continue
            # P3-⑪ fix: 排除反思 evidence 文本被误匹配为密码值
            # 反思系统产生的 flag evidence 常含"密码属强时效性事实"等描述性
            # 文本，密码正则会匹配到"属强时效性事实"这串汉字——这不是密码值
            # 而是元描述。不阻止会导致癌细胞式繁殖：反思→flag evidence
            # 含"密码"→L1 抽取器扫到→新密码残片入库→下一轮反思再 flag→无限循环
            if _is_reflection_evidence(val):
                continue
            stored = _mask_secret(val) if MASK_PASSWORDS else val
            _add(L1Fact(
                kind="password",
                value=stored,
                raw_value=val,
                snippet=m.group(0),
                content=(
                    f"密码（已脱敏）: {stored} 长度={len(val)} "
                    f"上下文: {_context_hint(m.group(0))}"
                    if MASK_PASSWORDS else
                    f"密码: {val} 上下文: {_context_hint(m.group(0))}"
                ),
                lifecycle_tag="reference",
            ))

    # 4) 偏好声明
    for rx in _PREFERENCE_RES:
        for m in rx.finditer(text):
            val = (m.group(2) if m.groups() and len(m.groups()) > 1 and m.group(2)
                   else m.group(1)).strip()
            if not val or len(val) < 2:
                continue
            _add(L1Fact(
                kind="preference",
                value=val,
                raw_value=val,
                snippet=m.group(0).strip(),
                content=f"偏好: {val} （自动抽取自用户表述）",
                lifecycle_tag="preference",
            ))

    return facts


# ── 提交 ──────────────────────────────────────────────────────────────────

# 写入失败可见性。
# 2026-11-19 事故复盘：commit_facts 的 except 只打一条 WARNING 就跳过，于是
# memories_au 触发器残缺（UPDATE 必抛）时，L1 记忆写入连续失败约 50 天、
# memories 表 9-28 之后再无新增，全程无告警。现在：失败计数 + 首次/每 N 次
# 打 ERROR（带栈），计数经 get_commit_stats() 暴露给健康检查与测试。
L1_FAILURE_LOG_EVERY = 50
_COMMIT_STATS: Dict[str, Any] = {
    "attempted": 0,   # 尝试写入的事实条数
    "committed": 0,   # 成功条数
    "failed": 0,      # 失败条数（累计，进程级）
    "last_error": None,
}


def get_commit_stats() -> Dict[str, Any]:
    """返回 L1 提交累计统计（进程级快照）。"""
    return dict(_COMMIT_STATS)


def reset_commit_stats() -> None:
    """清零统计（测试用）。"""
    _COMMIT_STATS.update(
        {"attempted": 0, "committed": 0, "failed": 0, "last_error": None}
    )


def commit_facts(facts: List[L1Fact]) -> int:
    """把抽取到的事实写入 L1（按 pointer_key 跨事实去重）。返回成功条数。"""
    if not facts:
        return 0
    from agent.memory_fabric import record as _mf_record, L1_NOTE

    committed = 0
    seen: set = set()
    for f in facts:
        if f.pointer_key in seen:
            continue
        seen.add(f.pointer_key)
        _COMMIT_STATS["attempted"] += 1
        try:
            _mf_record({
                "source": L1_AUTO_SOURCE,
                "pointer": f"l1auto#{f.pointer_key}",
                "layer": L1_NOTE,
                "type": f"l1_{f.kind}",
                "scope": "",
                "fts_content": f.content,
                "lifecycle_tag": f.lifecycle_tag,
            })
            committed += 1
            _COMMIT_STATS["committed"] += 1
        except Exception as exc:
            _COMMIT_STATS["failed"] += 1
            _COMMIT_STATS["last_error"] = f"{type(exc).__name__}: {exc}"
            failed = _COMMIT_STATS["failed"]
            # 首次失败必须可见（带完整栈），之后按阈值降噪，避免刷屏
            if failed == 1 or failed % L1_FAILURE_LOG_EVERY == 0:
                logger.error(
                    "L1 commit failed for %s（累计失败 %d 次）—— 记忆写入正在丢失，"
                    "请检查 memories 表触发器/FTS 索引",
                    f.kind, failed, exc_info=True,
                )
            else:
                logger.debug("L1 commit failed for %s (skip)", f.kind)
    return committed


def run_l1_extraction_for_turn(user_text: str, assistant_text: str) -> int:
    """每轮对话结束调用：扫描用户语 + 助手最终回复，抽取并提交 L1 事实。

    Args:
        user_text: 本轮用户原始输入。
        assistant_text: 本轮助手最终回复正文。
    Returns:
        本次成功写入 L1 的事实条数。
    """
    facts = extract_facts(user_text) + extract_facts(assistant_text)
    if not facts:
        return 0
    return commit_facts(facts)


def extract_facts_multi(texts: List[str]) -> List[L1Fact]:
    """对多段文本合并抽取（段间去重）。便于测试/批量扫描。"""
    out: List[L1Fact] = []
    seen: set = set()
    for t in texts:
        for f in extract_facts(t):
            if f.pointer_key in seen:
                continue
            seen.add(f.pointer_key)
            out.append(f)
    return out
