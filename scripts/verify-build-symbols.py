#!/usr/bin/env python3
"""构建产物符号探针 —— 拦住「源码修了、产物没重建」这一类静默失效。

背景：2026-11-23 的凭据泄露事故里，代码修复提交存在、测试全绿、结论宣布完成，
但机器上跑的 App 是 20 分钟前的旧构建，脱敏代码从未进包，日志继续落明文三小时。
这类缺陷在源码层无法被测试发现，只能在构建期用「产物自查」拦。

为什么必须拆 PYZ 而不是 grep 包内 .py：
    vermes-backend.spec 把 vermes_state.py / run_agent.py 等 10 个根级模块
    当 datas 拷进 _internal（第 63-73 行）。那是**文件副本**，不是执行体。
    真正被 import 的是 PYZ 里的字节码。PyInstaller 有增量缓存，
    存在「datas 是新的、PYZ 还是旧的」这种组合 —— 只 grep .py 会假绿灯。

用法：
    python scripts/verify-build-symbols.py /Applications/Vermes.app
    python scripts/verify-build-symbols.py dist-electron/mac-arm64/Vermes.app

退出码：0 全部通过；1 有断言失败（构建应视为失败）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

# ── 断言表 ────────────────────────────────────────────────────────────────
# 只放「一旦缺失就说明某类修复没进包」的锚点符号，不做全量符号清单维护。
REQUIRED_SYMBOLS: dict[str, tuple[str, ...]] = {
    # 对话正文落库脱敏（事故第二大泄露源）
    "vermes_state": (
        "_redact_for_storage",
        "_message_redaction_enabled",
        "VERMES_REDACT_MESSAGES",
    ),
    # embedding 外发前脱敏 + 轨迹落盘脱敏
    "agent.hybrid_retriever": ("embedding 落库脱敏不可用",),
    "agent.trajectory": ("轨迹落盘脱敏不可用",),
    # 日志与工具 I/O 脱敏
    "vermes_cli.vermes_log": ("RedactingFormatter", "_make_formatter"),
    "agent.raw_event": ("_redacted_preview",),
    # 全角分隔符 + 结构化导出脱敏（2.5.6）
    # `_COLON_ATOM` 是模块级名字，进 co_names；它存在即证明全角分支已编译进包。
    "agent.redact": ("_COLON_ATOM", "_EQUALS_ATOM", "redact_nested"),
    # 会话快照写入改用 redact_nested 覆盖 tool_calls/reasoning（2.5.6）
    "run_agent": ("redact_nested",),
}

# 反向探针：这个名字永远不该存在。若它「命中」，说明探针本身失效（比如
# strings_of 退化成返回全部源码），此时正向结果不可信 —— 一律判失败。
FORBIDDEN_SYMBOL = "__ensure_symbol_probe_is_live_zzz_20261123"

# ── 颜色 ──────────────────────────────────────────────────────────────────
if sys.stdout.isatty():
    GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
else:
    GREEN = RED = YELLOW = DIM = RESET = ""

failures: list[str] = []


def ok(msg: str) -> None:
    print(f"{GREEN}✅ {msg}{RESET}")


def fail(msg: str) -> None:
    failures.append(msg)
    print(f"{RED}❌ {msg}{RESET}")


def warn(msg: str) -> None:
    print(f"{YELLOW}⚠️  {msg}{RESET}")


def resolve_app(target: str) -> Path | None:
    p = Path(target).expanduser().resolve()
    if p.suffix == ".app" and p.is_dir():
        return p
    # 允许直接传 backend 目录，便于排查
    if p.name == "backend" and p.is_dir():
        return p
    print(f"{RED}不是 .app / backend 目录: {p}{RESET}")
    return None


def find_backend(app: Path) -> Path | None:
    if app.name == "backend":
        return app
    candidate = app / "Contents" / "Resources" / "backend"
    if candidate.is_dir():
        return candidate
    # Windows / Linux 布局兜底
    for alt in ("backend", "_internal"):
        c = app / alt
        if c.is_dir():
            return c
    return None


def collect_strings(code, acc: list[str]) -> None:
    """递归收集 code object 的字符串常量（含元组内嵌，_FTS_CORRUPT_MARKERS 这类）。"""
    for const in code.co_consts:
        if isinstance(const, str):
            acc.append(const)
        elif isinstance(const, tuple):
            for item in const:
                if isinstance(item, str):
                    acc.append(item)
                elif hasattr(item, "co_consts"):
                    collect_strings(item, acc)
        elif isinstance(const, frozenset):
            acc.extend(x for x in const if isinstance(x, str))
        elif hasattr(const, "co_consts"):
            collect_strings(const, acc)


def probe_pyz(backend: Path) -> None:
    try:
        from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
    except ImportError:
        warn("当前解释器没有 PyInstaller，跳过 PYZ 探针（用 .venv/bin/python 运行可启用）")
        return

    exe_name = "vermes.exe" if os.name == "nt" else "vermes"
    exe = backend / exe_name
    if not exe.is_file():
        # onedir 布局下可执行在 _internal 同级或内部
        for cand in (backend / "_internal" / exe_name, *backend.glob("*/" + exe_name)):
            if cand.is_file():
                exe = cand
                break
    if not exe.is_file():
        fail(f"找不到后端可执行文件（{backend}），无法验证执行体")
        return

    print(f"{DIM}   执行体: {exe}{RESET}")
    try:
        car = CArchiveReader(str(exe))
        pyz_bytes = car.extract("PYZ.pyz")
    except Exception as exc:  # noqa: BLE001
        fail(f"解不出 PYZ.pyz: {exc}")
        return

    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".pyz", delete=False) as fh:
        fh.write(pyz_bytes)
        pyz_path = fh.name
    try:
        zarc = ZlibArchiveReader(pyz_path)
        modules = set(zarc.toc)
        print(f"{DIM}   PYZ 模块数: {len(modules)}{RESET}")

        # 1) 反向探针先行：证明探针真的能读到符号
        probe_mod = "vermes_state" if "vermes_state" in modules else None
        if probe_mod is None:
            fail("PYZ 里没有 vermes_state —— 包结构异常")
            return
        blob = _module_blob(zarc, probe_mod)
        if blob is None:
            return
        if FORBIDDEN_SYMBOL in blob:
            fail("反向探针『命中』——符号收集逻辑失效，正向结果不可信")
            return
        ok("反向探针：不存在的符号确认缺失（探针有效）")

        # 2) 正向符号
        for module, symbols in REQUIRED_SYMBOLS.items():
            if module not in modules:
                fail(f"{module} 不在 PYZ 中")
                continue
            mod_blob = _module_blob(zarc, module)
            if mod_blob is None:
                continue
            missing = [s for s in symbols if s not in mod_blob]
            if missing:
                fail(f"{module} 缺符号: {', '.join(missing)}")
            else:
                ok(f"{module}: {len(symbols)} 个锚点符号全部命中")
    finally:
        os.unlink(pyz_path)


def _module_blob(zarc, module: str) -> str | None:
    try:
        code = zarc.extract(module)
    except Exception as exc:  # noqa: BLE001
        fail(f"{module} 字节码提取失败: {exc}")
        return None
    parts: list[str] = []
    collect_strings(code, parts)
    parts.extend(code.co_names)
    parts.extend(code.co_varnames)
    return "\n".join(parts)


def check_git_hash(backend: Path) -> None:
    """产物内嵌 gitHash 必须等于当前 HEAD —— 拦住「用旧产物交付」。"""
    meta = None
    for cand in backend.rglob("frontend-build.json"):
        meta = cand
        break
    if meta is None:
        warn("找不到 frontend-build.json（前端可能未走 vite 构建），跳过 hash 比对")
        return

    try:
        info = json.loads(meta.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        fail(f"frontend-build.json 解析失败: {exc}")
        return

    embedded = str(info.get("gitHash") or "")[:12]
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()[:12]
    except Exception as exc:  # noqa: BLE001
        warn(f"取不到 HEAD（{exc}），跳过 hash 比对")
        return

    if not embedded:
        fail("frontend-build.json 没有 gitHash 字段")
        return

    if embedded == head:
        ok(f"gitHash 对齐: {embedded} == HEAD")
    else:
        fail(f"gitHash 不匹配: 产物={embedded} HEAD={head} —— 产物不是用当前 HEAD 构建的")

    # 工作树脏时明确告警：此时产物内容与 HEAD 不等价，hash 对齐也可能误导
    try:
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        return
    if dirty:
        warn("工作树有未提交改动 —— 产物含 HEAD 之外的内容，勿作为交付凭据")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    app = resolve_app(sys.argv[1])
    if app is None:
        return 2
    backend = find_backend(app)
    if backend is None:
        print(f"{RED}找不到 backend 目录: {app}{RESET}")
        return 2

    print(f"=== 构建产物自查: {app.name} ===")
    print(f"{DIM}   backend: {backend}{RESET}\n")

    print("── PYZ 执行体符号 ──")
    probe_pyz(backend)

    print("\n── 产物体积/身份 ──")
    check_git_hash(backend)

    print()
    if failures:
        print(f"{RED}❌ {len(failures)} 项失败 —— 该产物不可交付{RESET}")
        return 1
    print(f"{GREEN}🎉 全部通过{RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
