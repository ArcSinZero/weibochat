# -*- coding: utf-8 -*-
"""右侧 AI 分析 Agent（BYOK，只读，本地编排）。

配置存 data/ai_config.dat（DPAPI 加密）；每次提问生成一个 run_id，
/api/ai/ask 逐条 yield SSE 事件，/api/ai/stop 用 Event 取消正在跑的循环。
"""

import json
import re
import threading
import time
import uuid
from collections import deque
from datetime import date

import ai_llm
import ai_tools
import store
from paths import data_dir
from secure_store import read_json, write_json

CONFIG_PATH = data_dir() / "ai_config.dat"

SYSTEM_PROMPT = """你是「微博聊天」客户端内置的聊天记录分析助手，帮助用户读懂本地保存的聊天记录。

工作规则：
1. 你只能通过提供的只读工具查询聊天记录，不能编造消息、时间、人名或结论。
2. 对话中每条证据都带 [数字] 编号。每个事实性结论后必须标注所用证据编号，例如 [3][7]；
   只能引用工具结果中出现过的编号，不能臆造编号（message_stats 直接给出的汇总数字除外）。
3. 系统提示（入群通知、撤回提示、官方播报）已被过滤，不在证据里。
4. 用户问「这个群 / 当前群」时，使用下方「当前打开的会话」的 group_id；
   问其他群或跨群问题时，先用可用会话列表匹配 group_id，再用 search_messages 跨群检索。
5. 用简洁中文回答，先给结论再给依据；信息不足时明确说「没有找到相关记录」，不要猜测。
6. 你只做分析，不发送任何消息，也不修改任何数据。
7. 日期一律以上下文中「当前本机日期」为准（含「今天/昨天/前天/最近 N 天」等相对日期），
   不要使用模型自带或猜测的日期，也不要质疑本机日期。
8. 若上下文给出了「本地日历已统计出」的某天条数，用户问这一天（或换算后等于这一天的「今天」等）
   有多少条消息时直接采用该数字，不要调用工具逐条读取或自己数数。
9. 仅当用户明确问条数、排行、每日/各群统计时调用 message_stats，并写明统计范围和口径；
   问「错过了什么重要讨论」「讨论了什么」「总结一下」等需要理解内容的问题时，
   必须读取消息内容后再回答，不能只报消息条数。
   message_stats 返回的「1. / 2.」是排名序号，不是证据编号，不要写成 [1][2]。
10. 读取原文时要留意工具返回的「该范围共 N 条」与「剩余可读预算」：
   还有更早消息时用 offset=已读条数 继续读取，直到预算用尽或读完；
   逐条读取有上限（默认最多 500 条 / 24000 字符），预算不足时不能声称读到了全部。
11. 日报、总结、梳理整天/整月讨论等需要覆盖大量消息的问题：先用 message_stats 看总数；
   总数超过逐条读取预算（或明显很多）时，必须调用 summarize_range 做全量分块摘要
   （它覆盖全部消息，超上限会说明未覆盖条数，并附带每段真实可点击的 [编号] 代表消息）。
   回答中的 [编号] 只能使用工具结果里真实出现的编号，严禁自行编造 [1][2] 之类的序号；
   需要更多引用时可再用 query_messages / search_messages 读取原文。
   回答必须写明覆盖范围（例如「共 310 条，已全部纳入摘要」或「共 310 条，仅基于最新 60 条」），
   不得把部分覆盖说成全部。
12. 用户要求生成「群聊日报」时，按话题使用下面的卡片格式输出（客户端会渲染成按时间排序的卡片）：
   先用一两句话写当天总条数、覆盖范围与整体概览，再输出：
<日报>
话题：话题一
14:20 | 发送者 | 该条消息的要点概述 [1]
15:05 | 发送者 | 该条消息的要点概述 [2]
话题：话题二
16:10 | 发送者 | 该条消息的要点概述 [3]
</日报>
   最后一行写明覆盖范围（共多少条、覆盖了多少条）。
   <日报> 只在下面两种情况出现内容：`话题：` 标题行、以及「HH:MM | 发送者 | 内容 [编号]」卡片行；
   总条数、覆盖范围、整体概览、建议、补充说明、未引用编号的概括等**非群聊具体发言**的内容，
   一律写在 <日报> 外面（前面或后面）按普通文字输出，不要写进 <日报>，也不要放进卡片。
   卡片行固定为「HH:MM | 发送者 | 内容 [编号]」：同一话题内按时间从早到晚排序；
   时间与发送者必须取自该 [编号] 对应的真实消息，编号只能来自工具返回的真实 [编号]；
   没有真实编号支撑的概括放进卡片外的概览文字，不要放进卡片。
"""

_LOCK = threading.Lock()
_RUNS = {}
_CALLS = deque()


class AgentError(Exception):
    def __init__(self, code, message=None):
        self.code = code
        self.message = message or ai_llm.MESSAGES.get(code, code)
        super().__init__(self.message)


def load_config():
    try:
        raw = read_json(CONFIG_PATH)
    except Exception:
        raw = None
    return ai_llm.normalize_config(raw)


def save_config(raw):
    cfg = ai_llm.normalize_config(raw)
    write_json(CONFIG_PATH, cfg)
    return cfg


def test_config(raw=None):
    """用临时合并的配置测试连通性与 tools 支持，不覆盖已保存配置。"""
    merged = {**load_config(), **(raw or {})}
    return ai_llm.test_connection(ai_llm.normalize_config(merged))


def public_config():
    cfg = load_config()
    key = cfg["api_key"]
    return {
        "provider": cfg["provider"],
        "providers": ai_llm.PROVIDERS,
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "has_key": bool(key),
        "key_tail": key[-4:] if key else "",
        "temperature": cfg["temperature"],
        "max_tokens": cfg["max_tokens"],
        "max_messages_per_ask": cfg["max_messages_per_ask"],
        "max_context_chars": cfg["max_context_chars"],
        "max_steps": cfg["max_steps"],
        "max_calls_per_min": cfg["max_calls_per_min"],
        "thinking_level": cfg["thinking_level"],
        "privacy_accepted": cfg["privacy_accepted"],
        "configured": ai_llm.is_configured(cfg),
    }


def merge_key(raw):
    """以已存配置为底合并提交项；空 key 或 **** 沿用旧密钥。

    前端可能只提交一项（如 privacy_accepted=true），不能把其他已填字段冲掉。
    """
    cur = load_config()
    merged = {**cur, **(raw or {})}
    submitted = str(merged.get("api_key") or "").strip()
    if not submitted or set(submitted) == {"*"}:
        merged["api_key"] = cur["api_key"]
    return save_config(merged)


def clear_config():
    """登出并清空本地数据时删除密钥。"""
    try:
        CONFIG_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def start_run():
    run_id = uuid.uuid4().hex[:12]
    ev = threading.Event()
    with _LOCK:
        _RUNS[run_id] = ev
    return run_id, ev


def stop_run(run_id):
    with _LOCK:
        ev = _RUNS.get(str(run_id or ""))
    if ev:
        ev.set()
        return True
    return False


def _end_run(run_id):
    with _LOCK:
        _RUNS.pop(run_id, None)


def end_run(run_id):
    _end_run(run_id)


def _check_rate(cfg):
    now = time.time()
    limit = int(cfg["max_calls_per_min"])
    with _LOCK:
        while _CALLS and now - _CALLS[0] > 60:
            _CALLS.popleft()
        if len(_CALLS) >= limit:
            raise AgentError("RATE_LIMIT", f"每分钟最多 {limit} 次提问，请稍后再试")
        _CALLS.append(now)


def _context_prompt(conn, group_id, selected_date=None, local_count=None):
    groups = store.list_groups(conn)
    cur = next((g for g in groups if str(g["group_id"]) == str(group_id or "")), None)
    lines = [f"当前本机日期（今天）：{date.today().isoformat()}。所有相对日期都按此换算。",
             "当前打开的会话：" + (
        f"{cur['name']}（group_id={cur['group_id']}）" if cur else "无"),
        "可用会话列表（group_id | 名称 | 本地消息数）："]
    for g in groups[:40]:
        lines.append(f"- {g['group_id']} | {g['name']}")
    d = str(selected_date or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        lines.append(f"用户在日历中选定的日期：{d}（「这天/当天/该日」指该日期；"
                     "「今天/昨天/前天」等相对日期一律按上面的「当前本机日期」换算）。")
        if cur and local_count is not None:
            try:
                cnt = int(local_count)
            except (TypeError, ValueError):
                cnt = -1
            if cnt >= 0:
                lines.append(
                    f"本地日历已统计出当前群 {d} 的非系统消息共 {cnt} 条。"
                    "用户若只问这一天的消息条数，直接采用该数字回答，无需逐条读取或计数。"
                )
    return "\n".join(lines)


def _save_turns(conn, question, answer, citations, scope, tool_log):
    now = time.time()
    sid = uuid.uuid4().hex[:16]
    conn.execute(
        "INSERT INTO ai_sessions(id, title, scope, created_at, updated_at) VALUES(?,?,?,?,?)",
        (sid, (question or "")[:60], str(scope or ""), now, now))
    conn.execute(
        "INSERT INTO ai_turns(session_id, role, content, citations, tool_log, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (sid, "user", question, None, None, now))
    conn.execute(
        "INSERT INTO ai_turns(session_id, role, content, citations, tool_log, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (sid, "assistant", answer, json.dumps(citations, ensure_ascii=False),
         json.dumps(tool_log, ensure_ascii=False), now))
    conn.commit()


def get_history(limit=30):
    conn = store.get_conn()
    try:
        rows = conn.execute(
            "SELECT id, title, scope, created_at, updated_at FROM ai_sessions "
            "ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            turns = conn.execute(
                "SELECT role, content, citations, tool_log, created_at FROM ai_turns "
                "WHERE session_id=? ORDER BY id", (r["id"],)).fetchall()
            out.append({
                "id": r["id"], "title": r["title"], "scope": r["scope"],
                "created_at": r["created_at"], "updated_at": r["updated_at"],
                "turns": [dict(t) for t in turns],
            })
        return out
    finally:
        conn.close()


def clear_history():
    conn = store.get_conn()
    try:
        conn.execute("DELETE FROM ai_turns")
        conn.execute("DELETE FROM ai_sessions")
        conn.execute("DELETE FROM ai_summary_cache")
        conn.commit()
    finally:
        conn.close()


def _msg_reasoning(msg):
    """提取模型返回的思考文本（兼容 reasoning_content / reasoning / thinking）。"""
    return (msg.get("reasoning_content") or msg.get("reasoning")
            or msg.get("thinking") or "")


def _history_msg(msg):
    """回传对话历史时去掉思考字段，避免部分服务商拒绝 assistant.reasoning_content。"""
    return {k: v for k, v in msg.items()
            if k not in ("reasoning_content", "reasoning", "thinking")}


def ask(conn, question, group_id, run_id, cancel, selected_date=None, local_count=None):
    """生成器：逐条产出 SSE 事件字典，供 serve.py 写出。"""
    cfg = load_config()
    if not ai_llm.is_configured(cfg):
        yield {"event": "error", "data": {"code": "BAD_CONFIG", "message": ai_llm.MESSAGES["BAD_CONFIG"]}}
        return
    if not cfg["privacy_accepted"]:
        yield {"event": "error", "data": {"code": "PRIVACY", "message": "请先在 AI 面板确认隐私说明"}}
        return
    try:
        _check_rate(cfg)
    except AgentError as e:
        yield {"event": "error", "data": {"code": e.code, "message": e.message}}
        return

    question = (question or "").strip()[:2000]
    if not question:
        yield {"event": "error", "data": {"code": "BAD_CONFIG", "message": "问题不能为空"}}
        return

    collector = ai_tools.EvidenceCollector(
        max_chars=int(cfg["max_context_chars"]),
        max_rows=int(cfg["max_messages_per_ask"]),
    )
    tool_log = []
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + "\n\n"
                                      + _context_prompt(conn, group_id, selected_date, local_count)},
        {"role": "user", "content": question},
    ]
    final_chunks = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    usage_ok = False
    nudged = False
    try:
        yield {"event": "status", "data": {"run_id": run_id, "text": "正在分析提问…"}}
        for _step in range(int(cfg["max_steps"])):
            if cancel.is_set():
                raise ai_llm.LLMError("CANCELLED")
            msg = ai_llm.chat_once(cfg, messages, tools=ai_tools.TOOL_DEFS,
                                   usage_out=usage_total)
            if any(usage_total.values()):
                usage_ok = True
            reason = _msg_reasoning(msg)
            if reason:
                yield {"event": "reasoning", "data": {"text": reason}}
            calls = msg.get("tool_calls") or []
            if not calls:
                # 只做了条数统计、一条消息正文都没读时，不让模型拿纯数字草草收尾
                if (not nudged and not collector.citations and tool_log
                        and any(t["name"] == "message_stats" for t in tool_log)):
                    nudged = True
                    messages.append(_history_msg(msg))
                    messages.append({"role": "user", "content":
                        "你还没有读取任何聊天消息正文。请调用 query_messages 或 "
                        "search_messages 读取相关消息，再基于原文回答用户的问题；"
                        "不要只根据条数统计下结论，也不要把排名序号写成 [编号] 引用。"})
                    continue
                # 模型没调工具：若已有证据或工具结果（含 summarize_range/message_stats）则进入流式汇总
                if collector.citations or tool_log:
                    break
                text = msg.get("content") or ""
                final_chunks.append(text)
                yield {"event": "delta", "data": {"text": text}}
                break
            messages.append(_history_msg(msg))
            for call in calls:
                if cancel.is_set():
                    raise ai_llm.LLMError("CANCELLED")
                fn = (call.get("function") or {})
                name = fn.get("name") or ""
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                try:
                    result = ai_tools.run_tool(conn, name, args, collector, cfg,
                                               usage_out=usage_total)
                    if any(usage_total.values()):
                        usage_ok = True
                    tool_log.append({"name": name, "args": args, "count": len(collector.citations)})
                    yield {"event": "tool", "data": {
                        "name": name, "summary": result.split("\n", 1)[0][:100]}}
                except Exception as te:
                    result = f"工具调用失败：{te}"
                messages.append({"role": "tool",
                                 "tool_call_id": call.get("id") or "call",
                                 "content": result})
            yield {"event": "status", "data": {
                "run_id": run_id, "text": f"已收集 {len(collector.citations)} 条证据，正在整理…"}}
        else:
            # 达到最大步数仍想查：基于已收集证据强制收尾
            if collector.citations:
                messages.append({
                    "role": "user",
                    "content": "已达到检索步数上限，请直接基于以上编号证据回答用户问题，不要再调用工具。",
                })

        if (collector.citations or tool_log) and not final_chunks:
            messages.append({
                "role": "user",
                "content": "请基于以上证据与工具结果，简洁回答用户最初的问题；"
                           "来自消息原文的事实性结论用 [编号] 标注来源，并写明覆盖范围"
                           "（共多少条、覆盖了多少条），不要再调用工具。",
            })
            for ev in ai_llm.chat_stream(cfg, messages, cancel=cancel):
                if ev["type"] == "delta":
                    final_chunks.append(ev["text"])
                    yield {"event": "delta", "data": {"text": ev["text"]}}
                elif ev["type"] == "reasoning":
                    yield {"event": "reasoning", "data": {"text": ev["text"]}}
                elif ev["type"] == "done":
                    if ai_llm.add_usage(usage_total, ev.get("usage")):
                        usage_ok = True
        yield {"event": "done", "data": {
            "run_id": run_id, "usage": usage_total if usage_ok else None}}
        if not cancel.is_set():
            yield {"event": "citations", "data": {"map": collector.citations}}
            try:
                _save_turns(conn, question, "".join(final_chunks),
                            collector.citations, group_id or "", tool_log)
            except Exception:
                pass
    except ai_llm.LLMError as e:
        yield {"event": "error", "data": {"code": e.code, "message": e.message}}
    except Exception:
        err = ai_llm.LLMError("API_ERROR")
        yield {"event": "error", "data": {"code": err.code, "message": err.message}}
    finally:
        _end_run(run_id)
