"""Blueprint: Session（会话历史管理）

Session listing, searching, detail, deletion, export, and recovery endpoints.
Uses vermes_state.SessionDB for persistence.
"""

import hashlib
import logging
import re
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, HTMLResponse

from vermes_cli.blueprints.helpers import _session_latest_descendant

session_bp = APIRouter(tags=["session"])
_log = logging.getLogger(__name__)

# 后台型会话来源：由系统任务（如 curator 技能审查 / 记忆反射）产生，
# 不应污染用户「我的对话」列表，仅在「后台任务」折叠区可见。
_BACKGROUND_SOURCES = {"curator"}


# ── route handlers ─────────────────────────────────────────────

async def get_sessions(limit: int = 20, offset: int = 0, background: bool = False, exclude_source: str = ""):
    try:
        from vermes_state import SessionDB

        db = SessionDB()
        try:
            if background:
                # 后台任务视图：只返回后台型来源（如 curator 审查），
                # 不污染用户的「我的对话」列表。
                all_sessions = db.list_sessions_rich(
                    limit=100000, offset=0, exclude_sources=[]
                )
                all_sessions = [
                    s for s in all_sessions if s.get("source") in _BACKGROUND_SOURCES
                ]
            else:
                # 取足够大的窗口，在内存中按“有消息优先、再按最近活动”重排，
                # 避免空壳会话（如批量产生的 telegram 空 session）淹没真实聊天。
                # 默认排除 web（本地 web 会话走前端 localStorage）与 curator
                # （后台审查任务），其余渠道(telegram/discord/cli…)照常展示。
                _exclude = ["web", "curator"]
                if exclude_source:
                    for _s in exclude_source.split(","):
                        _s = _s.strip()
                        if _s and _s not in _exclude:
                            _exclude.append(_s)
                all_sessions = db.list_sessions_rich(
                    limit=100000, offset=0, exclude_sources=_exclude
                )
            all_sessions.sort(
                key=lambda s: (
                    (s.get("message_count") or 0) > 0,
                    s.get("last_active") or s.get("started_at") or 0,
                ),
                reverse=True,
            )
            total = len(all_sessions)
            sessions = all_sessions[offset : offset + limit]
            now = time.time()
            for s in sessions:
                s["is_active"] = (
                    s.get("ended_at") is None
                    and (now - s.get("last_active", s.get("started_at", 0))) < 300
                )
            return {
                "sessions": sessions,
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        finally:
            db.close()
    except Exception:
        _log.exception("GET /api/sessions failed")
        raise HTTPException(status_code=500, detail="Internal server error")


async def search_sessions(q: str = "", limit: int = 20):
    """Full-text search across session message content using FTS5."""
    if not q or not q.strip():
        return {"results": []}
    try:
        from vermes_state import SessionDB

        db = SessionDB()
        try:
            # 清洗 FTS5 特殊操作符，防止注入
            cleaned = re.sub(r'\b(AND|OR|NOT|NEAR)\b', ' ', q.strip(), flags=re.IGNORECASE)
            cleaned = re.sub(r'[()"*]', ' ', cleaned)
            cleaned = cleaned.strip()
            if not cleaned:
                return {"results": []}
            terms = []
            for token in re.findall(r'\S+', cleaned):
                terms.append(token + "*")
            prefix_query = " ".join(terms)
            matches = db.search_messages(query=prefix_query, limit=limit)
            seen: dict = {}
            for m in matches:
                sid = m["session_id"]
                if sid not in seen:
                    seen[sid] = {
                        "session_id": sid,
                        "snippet": m.get("snippet", ""),
                        "role": m.get("role"),
                        "source": m.get("source"),
                        "model": m.get("model"),
                        "session_started": m.get("session_started"),
                    }
            return {"results": list(seen.values())}
        finally:
            db.close()
    except Exception:
        _log.exception("GET /api/sessions/search failed")
        raise HTTPException(status_code=500, detail="Search failed")


async def get_session_detail(session_id: str):
    from vermes_state import SessionDB

    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        session = db.get_session(sid) if sid else None
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        return session
    finally:
        db.close()


async def get_interaction_mode(session_id: str):
    """GET /api/sessions/{id}/interaction-mode — 获取会话交互模式。"""
    from vermes_state import SessionDB

    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        if not sid:
            raise HTTPException(status_code=404, detail="Session not found")
        mode = db.get_session_interaction_mode(sid)
        return {"session_id": sid, "mode": mode}
    finally:
        db.close()


async def set_interaction_mode(session_id: str, request: Request):
    """PUT /api/sessions/{id}/interaction-mode — 设置会话交互模式（craft/plan/ask）。"""
    from vermes_state import SessionDB

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    mode = body.get("mode")
    if mode not in ("craft", "plan", "ask"):
        raise HTTPException(
            status_code=400,
            detail=f"invalid mode '{mode}', must be one of: craft, plan, ask",
        )
    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        if not sid:
            raise HTTPException(status_code=404, detail="Session not found")
        updated = db.update_session_interaction_mode(sid, mode)
        if not updated:
            raise HTTPException(status_code=404, detail="Session not found")
        return {"session_id": sid, "mode": mode, "ok": True}
    finally:
        db.close()


async def get_session_latest_descendant(session_id: str):
    latest, path = _session_latest_descendant(session_id)
    if not latest:
        raise HTTPException(status_code=404, detail="Session not found")
    return {
        "requested_session_id": path[0] if path else session_id,
        "session_id": latest,
        "path": path,
        "changed": bool(path and latest != path[0]),
    }


async def get_session_messages(session_id: str):
    from vermes_state import SessionDB

    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        if not sid:
            raise HTTPException(status_code=404, detail="Session not found")
        messages = db.get_messages(sid)
        return {"session_id": sid, "messages": messages}
    finally:
        db.close()


async def send_from_desktop(session_id: str, request: Request):
    """步骤3：send-from-desktop 桥 —— 桌面代发渠道消息（web 进程侧）。

    只做三件事：校验 + 写 pending relay 信号 + 立即返回。
    - 不跑 agent（gateway 进程消费信号后走 _handle_message 管线）；
    - 不 append_message（gateway 管线自己落 user/assistant 消息，避免双写）；
    - 拒绝 source='web'（web 会话 relay 会绕回 web 进程形成环路）。
    认证：/api/sessions/* 非公开路径，web_server auth_middleware 已强制
    X-Vermes-Session-Token（即设计中的桌面 token 护栏）。
    """
    from vermes_state import SessionDB

    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    if len(text) > 20000:
        raise HTTPException(status_code=400, detail="text too long")

    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        session = db.get_session(sid) if sid else None
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        if (session.get("source") or "").lower() == "web":
            raise HTTPException(
                status_code=400,
                detail="web sessions cannot be relayed (use normal chat)",
            )
        # token 仅作 provenance 留痕落库（desktop_token 列）；真正的防伪造
        # 护栏是 auth_middleware 的 401（gateway 跨进程无 _SESSION_TOKEN 可验）。
        token = request.headers.get("X-Vermes-Session-Token", "")
        # P0.5+P3: 优先用前端传来的 delivery_id（A.4.4 退避重试全程复用同一 ID），
        # 缺省（旧客户端未带）才由服务端生成，保证向后兼容。
        delivery_id = (body.get("delivery_id") or "").strip() or str(uuid.uuid4())
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # P3 exactly-once: 同 delivery_id 已登记 ledger（pending/running/completed/failed
        # 任意状态）→ 直接返回该次 ack，绝不二次 request_desktop_relay。这是根治
        # 「响应丢失后前端重试 → 后端真执行两次 relay → 渠道重复回复」的最后一道防线。
        existing = db.get_outbound_intent(delivery_id)
        if existing is not None:
            st = existing.get("status", "pending")
            # 终态（sent/failed/expired）→ 带 terminal 标记：前端据此跳过 2s 轮询
            # 直接处理（failed 立即报错 / sent 立即拉取），不再白等一整轮。
            terminal = st in ("sent", "failed", "expired")
            return {
                "ok": True,
                "session_id": sid,
                "state": st,
                "delivery_id": delivery_id,
                "idempotent": True,
                "terminal": terminal,
                "error": existing.get("error"),
            }
        db.record_outbound_intent(
            delivery_id=delivery_id,
            session_id=sid,
            target=(session.get("source") or None),
            content_hash=content_hash,
            intent="desktop_relay",
            status="pending",
        )
        if not db.request_desktop_relay(sid, text, token, ttl=300.0, delivery_id=delivery_id):
            # relay 被拒（已有在途 relay）：清掉刚写的 pending ledger，避免脏数据。
            db.update_outbound_intent(delivery_id, status="failed",
                                      error="relay rejected: in-flight handoff exists")
            raise HTTPException(
                status_code=409,
                detail="another relay/handoff is already in flight for this session",
            )
        return {"ok": True, "session_id": sid, "state": "pending", "delivery_id": delivery_id}
    finally:
        db.close()


async def get_relay_state(session_id: str):
    """轮询 relay 进度（pending/running/completed/failed + error）。"""
    from vermes_state import SessionDB

    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        if not sid:
            raise HTTPException(status_code=404, detail="Session not found")
        state = db.get_desktop_relay_state(sid)
        return {"session_id": sid, "relay": state}
    finally:
        db.close()


async def delete_session_endpoint(session_id: str):
    from vermes_state import SessionDB
    from vermes_cli.blueprints.agent_cache import clean_agent_for_session

    db = SessionDB()
    try:
        if not db.delete_session(session_id):
            raise HTTPException(status_code=404, detail="Session not found")
        # Sync cleanup: release cached Agent instance for this session
        clean_agent_for_session(session_id)
        # P1-3: also drop in-memory + SQLite plan state (closes mem-leak gap, audit #1)
        try:
            from vermes_cli.blueprints.chat import clean_session_plan_state

            clean_session_plan_state(session_id)
        except Exception:
            pass  # best-effort cleanup
        return {"ok": True}
    finally:
        db.close()


# ── P1-2: 会话资产化 — 导出 / 恢复 ─────────────────────────────

async def export_session(session_id: str, format: str = "md"):
    """导出会话为 Markdown 或 HTML 格式。

    GET /api/sessions/{session_id}/export?format=md|html

    复用 session_recap.build_recap 思路，但输出完整对话而非摘要。
    """
    from vermes_state import SessionDB
    from vermes_cli.session_recap import build_recap

    fmt = (format or "md").lower().strip()
    if fmt not in ("md", "html"):
        raise HTTPException(status_code=400, detail="format must be 'md' or 'html'")

    db = SessionDB()
    try:
        sid = db.resolve_session_id(session_id)
        if not sid:
            raise HTTPException(status_code=404, detail="Session not found")
        session = db.get_session(sid)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        messages = db.get_messages(sid)
        title = session.get("title") or sid[:8]
        source = session.get("source") or ""
        created = session.get("created_at") or ""

        if fmt == "md":
            return _build_md_export(sid, title, source, created, messages)
        else:
            return HTMLResponse(content=_build_html_export(sid, title, source, created, messages))
    finally:
        db.close()


def _build_md_export(sid: str, title: str, source: str, created: str, messages: list) -> PlainTextResponse:
    """构建 Markdown 导出。"""
    lines = [
        f"# {title}",
        "",
        f"> Session ID: `{sid}`  ",
        f"> Source: {source or '—'}  ",
        f"> Created: {created or '—'}  ",
        f"> Exported: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}  ",
        f"> Messages: {len(messages)}",
        "",
        "---",
        "",
    ]
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        ts = msg.get("timestamp", "")
        role_label = {"user": "👤 User", "assistant": "🤖 Assistant", "system": "⚙️ System", "tool": "🔧 Tool"}.get(role, role)
        lines.append(f"## {role_label}")
        if ts:
            lines.append(f"*{ts}*")
        lines.append("")
        # tool_calls
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            for tc in tool_calls:
                fn = (tc.get("function") or {}).get("name", "unknown")
                args = (tc.get("function") or {}).get("arguments", "")
                lines.append(f"**🔧 Tool Call: `{fn}`**")
                lines.append(f"```json\n{args}\n```")
                lines.append("")
        if content:
            lines.append(str(content))
            lines.append("")
        # tool result
        if role == "tool":
            name = msg.get("name", "")
            if name:
                lines.append(f"*(Tool: {name})*")
                lines.append("")
        lines.append("---")
        lines.append("")
    return PlainTextResponse(content="\n".join(lines), media_type="text/markdown; charset=utf-8")


def _build_html_export(sid: str, title: str, source: str, created: str, messages: list) -> str:
    """构建 HTML 导出（独立可打开的页面）。"""
    import html as _html
    msg_html = []
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        ts = msg.get("timestamp", "")
        role_cls = {"user": "user", "assistant": "assistant", "system": "system", "tool": "tool"}.get(role, "other")
        role_label = {"user": "You", "assistant": "Assistant", "system": "System", "tool": "Tool"}.get(role, role)
        tool_calls_html = ""
        for tc in (msg.get("tool_calls") or []):
            fn = (tc.get("function") or {}).get("name", "unknown")
            args = (tc.get("function") or {}).get("arguments", "")
            tool_calls_html += f'<div class="tool-call"><span class="tool-name">🔧 {fn}</span><pre>{_html.escape(args)}</pre></div>'
        content_html = _html.escape(str(content)) if content else ""
        ts_html = f'<span class="ts">{_html.escape(ts)}</span>' if ts else ""
        msg_html.append(f'''<div class="msg {role_cls}"><div class="msg-header">{role_label} {ts_html}</div>{tool_calls_html}<div class="msg-content">{content_html}</div></div>''')
    return f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>{_html.escape(title)}</title><style>
body {{ font-family: -apple-system, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px; background: #fafafa; }}
h1 {{ color: #333; }}
.meta {{ color: #888; font-size: 13px; margin-bottom: 20px; }}
.msg {{ margin: 16px 0; padding: 12px 16px; border-radius: 12px; }}
.msg.user {{ background: #e3f2fd; }}
.msg.assistant {{ background: #e8f5e9; }}
.msg.system {{ background: #fff3e0; }}
.msg.tool {{ background: #f3e5f5; }}
.msg-header {{ font-weight: 600; font-size: 13px; margin-bottom: 8px; }}
.msg-content {{ white-space: pre-wrap; word-break: break-word; }}
.tool-call {{ margin: 8px 0; padding: 8px; background: rgba(0,0,0,0.05); border-radius: 8px; }}
.tool-name {{ font-weight: 600; }}
.tool-call pre {{ font-size: 12px; overflow-x: auto; margin: 4px 0; }}
.ts {{ color: #aaa; font-weight: 400; }}
hr {{ border: none; border-top: 1px solid #eee; margin: 20px 0; }}
</style></head><body>
<h1>{_html.escape(title)}</h1><div class="meta">Session: <code>{sid}</code> · Source: {source or '—'} · Created: {created or '—'} · Exported: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · Messages: {len(messages)}</div><hr>{"".join(msg_html)}</body></html>'''


async def session_recovery_check(session_id: str = ""):
    """检查会话完整性 / 崩溃恢复。

    GET /api/sessions/recovery?session_id=xxx
    - 不传 session_id：扫描所有会话，返回损坏/中断的会话列表
    - 传 session_id：检查指定会话是否完整（最后一条消息是否为 assistant 回复）
    """
    from vermes_state import SessionDB

    db = SessionDB()
    try:
        if session_id:
            sid = db.resolve_session_id(session_id)
            if not sid:
                raise HTTPException(status_code=404, detail="Session not found")
            messages = db.get_messages(sid)
            session = db.get_session(sid)
            if not messages:
                return {"session_id": sid, "status": "empty", "message": "会话无消息"}
            last_msg = messages[-1] if messages else {}
            last_role = last_msg.get("role", "")
            # 崩溃特征：最后一条是 user 但没有 assistant 回复
            is_interrupted = last_role == "user"
            return {
                "session_id": sid,
                "title": (session or {}).get("title", ""),
                "status": "interrupted" if is_interrupted else "complete",
                "last_role": last_role,
                "message_count": len(messages),
                "recoverable": is_interrupted,
                "last_user_message": last_msg.get("content", "")[:200] if is_interrupted else None,
            }
        else:
            # 扫描所有会话
            sessions = db.list_sessions(limit=100)
            interrupted = []
            for s in sessions:
                sid = s.get("id") or s.get("session_id", "")
                if not sid:
                    continue
                msgs = db.get_messages(sid)
                if msgs and msgs[-1].get("role") == "user":
                    interrupted.append({
                        "session_id": sid,
                        "title": s.get("title", ""),
                        "message_count": len(msgs),
                        "last_user_message": (msgs[-1].get("content") or "")[:200],
                    })
            return {"interrupted_count": len(interrupted), "sessions": interrupted}
    finally:
        db.close()


# ── registration ───────────────────────────────────────────────

async def delete_sessions_batch(request: Request):
    """DELETE /api/sessions/batch — 批量删除会话（body: {"ids": [...]}）。

    级联清理 messages / gui_messages，并逐个释放会话级缓存与计划态，
    避免批量删除后的内存泄漏（与单条 delete_session_endpoint 对齐）。
    """
    from vermes_cli.blueprints.agent_cache import clean_agent_for_session
    from vermes_state import SessionDB

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail="ids must be a non-empty array")
    # 规范化 + 去重，避免 SQL 拼接出错
    ids = list({str(i) for i in ids})
    if len(ids) > 500:
        raise HTTPException(status_code=400, detail="too many ids (max 500)")

    db = SessionDB()
    try:
        for sid in ids:
            try:
                clean_agent_for_session(sid)
            except Exception:
                pass
            try:
                from vermes_cli.blueprints.chat import clean_session_plan_state

                clean_session_plan_state(sid)
            except Exception:
                pass
        deleted = db.bulk_delete_sessions(ids)
        return {"ok": True, "deleted": deleted}
    finally:
        db.close()


async def cleanup_sessions_by_source(request: Request):
    """POST /api/sessions/cleanup — 一键清理某来源的全部会话。

    body: {"source": "curator"}。用于把后台任务（如 curator 审查）产生的
    会话一次性清掉，不必逐条选择。
    """
    from vermes_cli.blueprints.agent_cache import clean_agent_for_session
    from vermes_state import SessionDB

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    source = (body.get("source") if isinstance(body, dict) else None) or ""
    source = source.strip()
    if not source:
        raise HTTPException(status_code=400, detail="source required")

    db = SessionDB()
    try:
        # include_empty=True：后台任务会话可能 message_count=0（预创建壳），也要清理
        all_sessions = db.list_sessions_rich(
            limit=100000, offset=0, source=source, include_empty=True
        )
        ids = [s["id"] for s in all_sessions]
        if not ids:
            return {"ok": True, "deleted": 0, "source": source}
        for sid in ids:
            try:
                clean_agent_for_session(sid)
            except Exception:
                pass
            try:
                from vermes_cli.blueprints.chat import clean_session_plan_state

                clean_session_plan_state(sid)
            except Exception:
                pass
        deleted = db.bulk_delete_sessions(ids)
        return {"ok": True, "deleted": deleted, "source": source}
    finally:
        db.close()


def register_to(app):
    """Register session routes on the FastAPI app."""
    # 注意：/batch 与 /cleanup 必须在 /{session_id} 之前注册，
    # 否则 "batch"/"cleanup" 会被 {session_id} 路径参数吞掉。
    app.add_api_route(
        "/api/sessions/batch", delete_sessions_batch, methods=["DELETE"], name="delete_sessions_batch"
    )
    app.add_api_route(
        "/api/sessions/cleanup", cleanup_sessions_by_source, methods=["POST"], name="cleanup_sessions_by_source"
    )
    app.add_api_route("/api/sessions", get_sessions, methods=["GET"], name="get_sessions")
    app.add_api_route(
        "/api/sessions/search", search_sessions, methods=["GET"], name="search_sessions"
    )
    app.add_api_route(
        "/api/sessions/{session_id}",
        get_session_detail,
        methods=["GET"],
        name="get_session_detail",
    )
    app.add_api_route(
        "/api/sessions/{session_id}/interaction-mode",
        get_interaction_mode,
        methods=["GET"],
        name="get_interaction_mode",
    )
    app.add_api_route(
        "/api/sessions/{session_id}/interaction-mode",
        set_interaction_mode,
        methods=["PUT"],
        name="set_interaction_mode",
    )
    app.add_api_route(
        "/api/sessions/{session_id}/latest-descendant",
        get_session_latest_descendant,
        methods=["GET"],
        name="session_latest_descendant",
    )
    app.add_api_route(
        "/api/sessions/{session_id}/messages",
        get_session_messages,
        methods=["GET"],
        name="get_session_messages",
    )
    app.add_api_route(
        "/api/sessions/{session_id}/send-from-desktop",
        send_from_desktop,
        methods=["POST"],
        name="send_from_desktop",
    )
    app.add_api_route(
        "/api/sessions/{session_id}/relay-state",
        get_relay_state,
        methods=["GET"],
        name="get_relay_state",
    )
    app.add_api_route(
        "/api/sessions/{session_id}",
        delete_session_endpoint,
        methods=["DELETE"],
        name="delete_session",
    )
    # P1-2: 会话资产化
    app.add_api_route(
        "/api/sessions/{session_id}/export",
        export_session,
        methods=["GET"],
        name="export_session",
    )
    app.add_api_route(
        "/api/sessions/recovery",
        session_recovery_check,
        methods=["GET"],
        name="session_recovery_check",
    )
    # Vermes GUI 消息持久化
    app.add_api_route("/api/gui/messages/{session_id}", save_gui_messages, methods=["POST"], name="save_gui_messages")
    app.add_api_route("/api/gui/messages/{session_id}", load_gui_messages, methods=["GET"], name="load_gui_messages")
    app.add_api_route("/api/gui/messages/{session_id}", delete_gui_messages, methods=["DELETE"], name="delete_gui_messages")
    app.add_api_route("/api/gui/sessions", list_gui_sessions, methods=["GET"], name="list_gui_sessions")


blueprint = session_bp


# ── Vermes GUI 消息持久化 (JSON 文件存储) ─────────────────────────────

import json as _json
from pathlib import Path as _Path

_MSG_DIR = _Path.home() / ".vermes" / "messages"


def _validate_session_id(session_id: str) -> str:
    """校验 session_id 防止路径穿越攻击"""
    if not session_id or not isinstance(session_id, str):
        raise ValueError("session_id 不能为空")
    # 只允许字母、数字、连字符、下划线、点
    if not re.match(r'^[a-zA-Z0-9._-]+$', session_id):
        raise ValueError(f"session_id 含非法字符: {session_id!r}")
    # 防止路径穿越（.. 或绝对路径）
    resolved = (_MSG_DIR / f"{session_id}.json").resolve()
    if not str(resolved).startswith(str(_MSG_DIR.resolve())):
        raise ValueError(f"session_id 路径穿越: {session_id!r}")
    return session_id

async def save_gui_messages(session_id: str, request: Request):
    """Save GUI messages for a session (JSON file storage)."""
    session_id = _validate_session_id(session_id)
    _MSG_DIR.mkdir(parents=True, exist_ok=True)
    body = await request.json()
    messages = body.get("messages", [])
    msg_file = _MSG_DIR / f"{session_id}.json"
    # 前端 POST 上来的是内存态原文；落盘前脱敏，与 /save、TUI session.save
    # 同一条出口。读回时 GUI 看到的是 ***，与 state.db 里的形态一致。
    from agent.redact import redact_nested

    msg_file.write_text(
        _json.dumps(redact_nested(messages), ensure_ascii=False), encoding="utf-8"
    )
    return {"ok": True, "count": len(messages)}

async def load_gui_messages(session_id: str):
    """Load GUI messages for a session."""
    session_id = _validate_session_id(session_id)
    msg_file = _MSG_DIR / f"{session_id}.json"
    if not msg_file.exists():
        return {"messages": []}
    try:
        messages = _json.loads(msg_file.read_text(encoding="utf-8"))
        return {"messages": messages}
    except Exception:
        return {"messages": []}

async def delete_gui_messages(session_id: str):
    """Delete GUI messages for a session."""
    session_id = _validate_session_id(session_id)
    msg_file = _MSG_DIR / f"{session_id}.json"
    if msg_file.exists():
        msg_file.unlink()
    return {"ok": True}

async def list_gui_sessions():
    """List all GUI sessions with messages."""
    _MSG_DIR.mkdir(parents=True, exist_ok=True)
    sessions = []
    for f in sorted(_MSG_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            msgs = _json.loads(f.read_text(encoding="utf-8"))
            sessions.append({
                "id": f.stem,
                "message_count": len(msgs),
                "last_modified": f.stat().st_mtime,
            })
        except Exception:
            pass
    return {"sessions": sessions}
