# -*- coding: utf-8 -*-
"""右侧 AI Agent 的只读工具集。

安全边界：
- 只有白名单四个只读工具，全部参数化 SQL，不接受模型传入的任意 SQL；
- 统一复用 store.NOT_SYS_SQL 与 display_name_sql，系统提示不进证据、昵称口径与界面一致；
- 每条证据带 [n] 编号并保存 mid 映射，前端只把真实存在的编号渲染为可点击引用；
- summarize_range 对全量消息分块调用模型提炼要点（map-reduce），并为每段登记少量真实代表消息供 [编号] 点击引用。
"""

import re
from datetime import date, timedelta

import ai_llm
import store

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "query_messages",
            "description": ("按群、时间、发送人或关键词读取聊天消息（按时间正序）。用于查看原文、找引用证据。"
                            "结果会告知该范围总条数与本次可读预算；若还有更早消息未读，"
                            "可带 offset 继续读取（offset=已读条数）。"
                            "若该范围消息很多且需要覆盖全部内容做日报/总结，改用 summarize_range。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群/会话 ID，从 list_groups 或当前会话获取"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
                    "sender_id": {"type": "string", "description": "发送者 uid，可省略"},
                    "keyword": {"type": "string", "description": "正文包含的词，可省略"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 100，上限由配置决定"},
                    "offset": {"type": "integer",
                               "description": "从最新消息往前跳过的条数，默认 0；续读更早的消息时填已读条数"},
                },
                "required": ["group_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "summarize_range",
            "description": ("按群与日期范围对【全部】非系统消息做分块摘要（map-reduce）：300 条以内一次请求完成，"
                            "超过 300 条才按每 300 条一段逐段提炼（最多 10 段 = 3000 条，超出会明确告知未覆盖条数），"
                            "同时为每段挑出少量真实代表性消息并登记为可点击的 [编号] 引用。"
                            "适合日报、总结、「错过了哪些重要讨论」等需要覆盖大量消息的语义问题；"
                            "回答里只能用本工具返回的真实 [编号] 引用，不要自行编造编号。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群/会话 ID"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
                    "focus": {"type": "string",
                              "description": "摘要侧重点，例如「技术故障」「争议与结论」，可省略"},
                },
                "required": ["group_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_messages",
            "description": "按关键词在全部群或指定群检索聊天消息，适合回答「谁说过 X」「关于 X 的讨论」。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "要检索的关键词"},
                    "group_id": {"type": "string", "description": "限定群 ID，省略则跨群检索"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 50，上限 100"},
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "message_stats",
            "description": ("全量精确统计非系统消息的条数与排行（SQL 聚合，不受逐条读取上限影响）。"
                            "仅用于明确问「谁说话最多」「本月/某天发了多少条」「每天消息数」等纯计数/排行问题；"
                            "「本月」指当月 1 日到今天。本工具不含消息正文，若问题涉及讨论内容、观点、事件或"
                            "「错过了什么重要讨论」，必须继续调用 query_messages / search_messages 读取原文，"
                            "不能只报条数。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "限定群 ID，省略则统计全部群"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
                    "by": {"type": "string", "enum": ["sender", "day", "group"],
                           "description": "分组维度：sender=按发送者排行（默认），day=按天，group=按群"},
                    "limit": {"type": "integer", "description": "排行返回前几条，默认 10，上限 30"},
                },
                "required": [],
            },
        },
    },
]

MAX_DAYS = 90
MAX_STATS_DAYS = 3650
MAX_KEYWORD = 60

# summarize_range 分块参数：≤300 条单请求、超长才分段（瓶颈是 RPM 而非 TPM，优先减少请求数）
SUMMARIZE_CHUNK = 300
SUMMARIZE_MAX_CHUNKS = 10
SUMMARIZE_BLOCK_CHARS = 32000
SUMMARIZE_REP_PER_CHUNK = 3

_SUMMARY_SYSTEM = (
    "你是聊天记录分块摘要助手。请客观提炼给定聊天片段的核心内容：主要话题、"
    "关键事实与结论、重要观点或分歧、值得注意的发言。不要编造片段中没有的信息，"
    "不要写「以下」「综上」等套话，用简洁的中文分点列出（不超过 220 字）。"
)


class ToolError(Exception):
    pass


def _date_range(date_from, date_to, max_days=MAX_DAYS):
    """校验日期格式与最大跨度，返回 (from, to)。"""
    out = []
    for s in (date_from, date_to):
        s = (s or "").strip()
        if not s:
            out.append(None)
            continue
        try:
            out.append(date.fromisoformat(s).isoformat())
        except ValueError:
            raise ToolError("日期格式应为 YYYY-MM-DD")
    if out[0] and out[1]:
        d0, d1 = date.fromisoformat(out[0]), date.fromisoformat(out[1])
        if (d1 - d0).days > max_days:
            raise ToolError(f"单次查询时间跨度不能超过 {max_days} 天，请缩小范围")
        if d0 > d1:
            raise ToolError("起始日期不能晚于结束日期")
    return out[0], out[1]


def _valid_groups(conn):
    return {str(r["group_id"]): r["name"] for r in store.list_groups(conn)}


def _clean_text(s, limit=300):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


class EvidenceCollector:
    """按出现顺序给证据编号，去重并控制总字符预算。"""

    def __init__(self, max_chars=24000, max_rows=200):
        self.max_chars = max_chars
        self.max_rows = max_rows
        self.seen = set()
        self.citations = []
        self.used_chars = 0
        self.truncated = False

    def add(self, row, group_name, display_name):
        key = (str(row["group_id"]), str(row["msg_key"]))
        if key in self.seen:
            return False
        if len(self.citations) >= self.max_rows:
            self.truncated = True
            return False
        text = _clean_text(row["content"])
        line = f"[{len(self.citations) + 1}] {row['time_str'] or ''} | {group_name} | {display_name}：{text}"
        if self.used_chars + len(line) > self.max_chars:
            self.truncated = True
            return False
        self.seen.add(key)
        self.citations.append({
            "n": len(self.citations) + 1,
            "mid": str(row["msg_key"]),
            "group_id": str(row["group_id"]),
            "group_name": group_name,
            "time": row["time_str"] or "",
            "sender": display_name or "未知成员",
            "text": text,
        })
        self.used_chars += len(line)
        return True

    def as_prompt_text(self):
        lines = [f"[{c['n']}] {c['time']} | {c['group_name']} | {c['sender']}：{c['text']}"
                 for c in self.citations]
        if self.truncated:
            lines.append("（结果已达上限，仅展示部分消息；如需更精确请缩小时间范围或加关键词）")
        return "\n".join(lines)


def _count_rows(conn, group_id=None, keyword=None, sender_id=None,
                date_from=None, date_to=None):
    """与 _fetch_rows 相同过滤条件下的非系统消息总数。"""
    sql = f"SELECT COUNT(*) AS c {store.MSG_FROM} WHERE {store.NOT_SYS_SQL}"
    params = []
    if group_id:
        sql += " AND m.group_id = ?"
        params.append(group_id)
    if sender_id:
        sql += " AND m.sender_id = ?"
        params.append(str(sender_id))
    if keyword:
        sql += " AND m.content LIKE ?"
        params.append("%" + keyword + "%")
    if date_from:
        sql += " AND m.time_str >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND m.time_str <= ?"
        params.append(date_to + "~")
    return conn.execute(sql, params).fetchone()["c"]


def _fetch_rows(conn, group_id=None, keyword=None, sender_id=None,
                date_from=None, date_to=None, limit=100, offset=0):
    """统一底层查询：系统提示过滤、JOIN 显示名、mid 数值倒序；offset 从最新往前跳过。"""
    name_expr = store.display_name_sql(conn)
    sql = (f"SELECT m.group_id, m.msg_key, m.time_str, m.content, m.sender_id, "
           f"{name_expr} AS display_name {store.MSG_FROM} "
           f"WHERE {store.NOT_SYS_SQL}")
    params = []
    if group_id:
        sql += " AND m.group_id = ?"
        params.append(group_id)
    if sender_id:
        sql += " AND m.sender_id = ?"
        params.append(str(sender_id))
    if keyword:
        sql += " AND m.content LIKE ?"
        params.append("%" + keyword + "%")
    if date_from:
        sql += " AND m.time_str >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND m.time_str <= ?"
        params.append(date_to + "~")
    sql += " ORDER BY CAST(m.msg_key AS INTEGER) DESC LIMIT ? OFFSET ?"
    params.extend([int(limit), max(0, int(offset))])
    # 取回的是最新 N 条，翻转成时间正序便于模型理解对话
    return list(reversed(conn.execute(sql, params).fetchall()))


def _fetch_chunk_asc(conn, group_id, date_from, date_to, offset, limit):
    """按时间正序分块读取（配合 summarize_range 按段落顺序覆盖全量）。"""
    name_expr = store.display_name_sql(conn)
    sql = (f"SELECT m.group_id, m.msg_key, m.time_str, m.content, m.sender_id, "
           f"{name_expr} AS display_name {store.MSG_FROM} "
           f"WHERE {store.NOT_SYS_SQL} AND m.group_id = ?")
    params = [group_id]
    if date_from:
        sql += " AND m.time_str >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND m.time_str <= ?"
        params.append(date_to + "~")
    sql += " ORDER BY CAST(m.msg_key AS INTEGER) ASC LIMIT ? OFFSET ?"
    params.extend([int(limit), max(0, int(offset))])
    return conn.execute(sql, params).fetchall()


def _fetch_fts(conn, keyword, group_id=None, date_from=None, date_to=None, limit=50):
    """FTS5 trigram 检索；1~2 字关键词回退 LIKE。"""
    kw = keyword.strip()
    if len(kw) >= 3:
        safe = kw[:MAX_KEYWORD].replace('"', '""')
        name_expr = store.display_name_sql(conn)
        sql = (f"SELECT m.group_id, m.msg_key, m.time_str, m.content, m.sender_id, "
               f"{name_expr} AS display_name {store.MSG_FROM} "
               f"JOIN messages_fts f ON f.rowid = m.id "
               f"WHERE messages_fts MATCH ? AND {store.NOT_SYS_SQL}")
        params = ['"' + safe + '"']
    else:
        return _fetch_rows(conn, group_id=group_id, keyword=kw,
                           date_from=date_from, date_to=date_to, limit=limit)
    if group_id:
        sql += " AND m.group_id = ?"
        params.append(group_id)
    if date_from:
        sql += " AND m.time_str >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND m.time_str <= ?"
        params.append(date_to + "~")
    sql += " ORDER BY CAST(m.msg_key AS INTEGER) DESC LIMIT ?"
    params.append(int(limit))
    return list(reversed(conn.execute(sql, params).fetchall()))


def _stats_query(conn, args, groups):
    """全量 SQL 聚合统计，不占 EvidenceCollector 的逐条证据预算。"""
    d0, d1 = _date_range(args.get("date_from"), args.get("date_to"), MAX_STATS_DAYS)
    gid = str(args.get("group_id") or "").strip() or None
    if gid and gid not in groups:
        raise ToolError(f"无效的群 ID：{gid}")
    by = str(args.get("by") or "sender").strip().lower()
    if by not in ("sender", "day", "group"):
        raise ToolError("by 只能是 sender / day / group")
    try:
        limit = max(1, min(int(args.get("limit") or 10), 30))
    except (TypeError, ValueError):
        limit = 10
    where = [store.NOT_SYS_SQL]
    params = []
    if gid:
        where.append("m.group_id = ?")
        params.append(gid)
    if d0:
        where.append("m.time_str >= ?")
        params.append(d0)
    if d1:
        where.append("m.time_str <= ?")
        params.append(d1 + "~")
    w = " AND ".join(where)
    name_expr = store.display_name_sql(conn)
    total = conn.execute(
        f"SELECT COUNT(*) AS c {store.MSG_FROM} WHERE {w}", params).fetchone()["c"]
    if by == "sender":
        expr, label, sort = name_expr, "发送者", "c DESC, k ASC"
    elif by == "day":
        expr, label, sort = "substr(m.time_str, 1, 10)", "日期", "c DESC, k DESC"
    else:
        expr, label, sort = "m.group_id", "群", "c DESC, k ASC"
    rows = conn.execute(
        f"SELECT {expr} AS k, COUNT(*) AS c {store.MSG_FROM} WHERE {w} "
        f"GROUP BY k ORDER BY {sort} LIMIT ?", params + [limit]).fetchall()
    scope = "全部群" if not gid else f"群「{groups[gid]}」"
    rng = f"{d0 or '最早'} ~ {d1 or '最新'}"
    lines = [f"统计范围：{scope}，日期 {rng}，非系统消息共 {total} 条。",
             f"按{label}排行（前 {limit}）："]
    for i, r in enumerate(rows, 1):
        k = r["k"]
        if by == "group":
            k = f"{groups.get(str(k), '未知群')}（{k}）"
        lines.append(f"{i}. {k}：{r['c']} 条")
    if not rows:
        lines.append("（该范围内没有非系统消息）")
    lines.append("注：以上仅为条数统计，不含消息内容，且「1. / 2.」是排名序号不是证据编号；"
                 "若用户问的是讨论内容、观点、事件或「重要讨论」，请读取消息原文后再回答："
                 "条数不多可用 query_messages / search_messages；"
                 "条数超过逐条读取预算、且需要日报或总结全部内容时，必须调用 summarize_range "
                 "做全量分块摘要，不能只读一部分就当成全部。")
    return "\n".join(lines)


def _pick_representative_rows(rows, k):
    """从一段消息里挑 k 条有内容、时间分布较均匀的代表性消息（供真实 [编号] 引用）。"""
    cands = [(i, r) for i, r in enumerate(rows)
             if len(_clean_text(r["content"], 200)) >= 12]
    pool = cands or list(enumerate(rows))
    if len(pool) <= k:
        return [r for _, r in pool]
    ranked = sorted(pool, key=lambda ir: len(_clean_text(ir[1]["content"], 200)),
                    reverse=True)[:k * 3]
    ranked.sort(key=lambda ir: ir[0])
    return [ranked[round(j * (len(ranked) - 1) / max(1, k - 1))][1] for j in range(k)]


def _summarize_range(conn, args, groups, cfg, usage_out=None, collector=None, cancel=None):
    """对范围内全部非系统消息做分块摘要（map-reduce），并登记真实可点击的 [编号] 代表消息。"""
    gid = str(args.get("group_id") or "").strip()
    if not gid or gid not in groups:
        raise ToolError(f"无效的群 ID：{gid or '空'}")
    d0, d1 = _date_range(args.get("date_from"), args.get("date_to"), MAX_STATS_DAYS)
    focus = re.sub(r"\s+", " ", str(args.get("focus") or "")).strip()[:100]
    total = _count_rows(conn, group_id=gid, date_from=d0, date_to=d1)
    gname = groups[gid]
    rng = f"{d0 or '最早'} ~ {d1 or '最新'}"
    if total == 0:
        return f"群「{gname}」{rng} 没有非系统消息，无法生成摘要。"

    covered = min(total, SUMMARIZE_CHUNK * SUMMARIZE_MAX_CHUNKS)
    chunks = (covered + SUMMARIZE_CHUNK - 1) // SUMMARIZE_CHUNK
    map_cfg = {**cfg, "thinking_level": "off", "temperature": 0.2}
    lines = [f"分块摘要：群「{gname}」{rng} 共 {total} 条非系统消息，"
             f"本次摘要 {covered}/{total} 条（{chunks} 段）："]
    if total > covered:
        lines.append(f"注意：受单次分块上限（{SUMMARIZE_MAX_CHUNKS} 段 × {SUMMARIZE_CHUNK} 条 = "
                     f"{covered} 条）限制，仅摘要了最早的 {covered} 条，剩余 {total - covered} 条"
                     f"未覆盖；请缩小日期范围分段多次调用，或在回答中明确说明未覆盖范围。")
    blocks = 0
    rep_lines = []
    for i in range(chunks):
        if cancel is not None and cancel.is_set():
            raise ai_llm.LLMError("CANCELLED")
        offset = i * SUMMARIZE_CHUNK
        rows = _fetch_chunk_asc(conn, gid, d0, d1, offset, SUMMARIZE_CHUNK)
        if not rows:
            break
        blocks += 1
        t0, t1 = rows[0]["time_str"] or "", rows[-1]["time_str"] or ""
        body_lines, used = [], 0
        for r in rows:
            line = f"{r['time_str'] or ''} | {r['display_name'] or '未知成员'}：{_clean_text(r['content'], 200)}"
            if used + len(line) > SUMMARIZE_BLOCK_CHARS:
                body_lines.append("（本段消息过长，后面部分已截断）")
                break
            body_lines.append(line)
            used += len(line)
        # 每段挑少量真实消息登记为可点击 [编号]，让日报里的引用能跳回原文
        chunk_reps = []
        if collector is not None:
            # 段变大后按条数放宽代表消息数，避免单请求时 [编号] 引用过少
            rep_k = min(12, max(SUMMARIZE_REP_PER_CHUNK, len(rows) // 12))
            for r in _pick_representative_rows(rows, rep_k):
                if collector.add(r, gname, r["display_name"]):
                    c = collector.citations[-1]
                    rep_line = f"[{c['n']}] {c['time']} | {c['sender']}：{c['text']}"
                    chunk_reps.append(rep_line)
                    rep_lines.append(rep_line)
        focus_line = f"重点关注：{focus}。\n" if focus else ""
        rep_hint = ("本段可用于引用的真实消息 [编号]（可点击跳转，不要编造其他编号）：\n"
                    + "\n".join(chunk_reps) + "\n") if chunk_reps else ""
        user_prompt = (f"以下是群「{gname}」{rng} 聊天记录的第 {i + 1}/{chunks} 段"
                       f"（第 {offset + 1}~{offset + len(rows)} 条 / 共 {total} 条）。\n"
                       f"{focus_line}{rep_hint}请提炼本段要点：\n" + "\n".join(body_lines))
        try:
            msg = ai_llm.chat_once(map_cfg, [
                {"role": "system", "content": _SUMMARY_SYSTEM},
                {"role": "user", "content": user_prompt},
            ], timeout=120, usage_out=usage_out, cancel=cancel)
            summary = (msg.get("content") or "").strip() or "（本段未返回要点）"
        except ai_llm.LLMError as e:
            # 取消或限流必须立刻中断整次工具，不能继续把剩余段打出去
            if e.code in ("CANCELLED", "RATE_LIMIT"):
                raise
            summary = f"（本段摘要失败：{e.message}）"
        except Exception as e:
            summary = f"（本段摘要失败：{e}）"
        lines.append(f"【第 {i + 1} 段：第 {offset + 1}~{offset + len(rows)} 条，{t0} ~ {t1}】")
        lines.append(summary)
    if rep_lines:
        lines.append("可点击引用的真实代表性消息 [编号]（回答中只能引用下列编号，禁止编造）：\n"
                     + "\n".join(rep_lines))
    lines.append("注：以上为全量覆盖的分块摘要；回答中的 [编号] 必须来自上述真实消息，"
                 "不得自行编造编号；如需更多引用可再用 query_messages / search_messages 读取原文；"
                 "若用户要「群聊日报」，须按话题用卡片格式输出："
                 "<日报> 话题：话题名 / HH:MM | 发送者 | 要点 [编号] / … </日报>，"
                 "<日报> 内只能有话题行与卡片行，总条数/覆盖范围/概览/说明等非具体发言的内容"
                 "一律写在 <日报> 外面按普通文字输出；"
                 "卡片数量不得超过上述真实编号数量，宁可少写卡片，也不要编造编号或消息内容；"
                 "同一话题内按时间从早到晚排序；回答时须写明覆盖范围（共多少条、覆盖了多少条）。")
    return "\n".join(lines)


def run_tool(conn, name, args, collector, cfg, usage_out=None, cancel=None):
    """执行白名单工具，返回给模型的简明文本结果。"""
    args = args if isinstance(args, dict) else {}
    groups = _valid_groups(conn)
    if name == "message_stats":
        return _stats_query(conn, args, groups)
    if name == "summarize_range":
        return _summarize_range(conn, args, groups, cfg, usage_out, collector, cancel)
    d0, d1 = _date_range(args.get("date_from"), args.get("date_to"))

    if name == "query_messages":
        gid = str(args.get("group_id") or "").strip()
        if not gid or gid not in groups:
            raise ToolError(f"无效的群 ID：{gid or '空'}")
        try:
            offset = max(0, min(int(args.get("offset") or 0), 1000000))
        except (TypeError, ValueError):
            offset = 0
        keyword = (args.get("keyword") or "").strip() or None
        sender_id = (args.get("sender_id") or "").strip() or None
        total = _count_rows(conn, group_id=gid, keyword=keyword, sender_id=sender_id,
                            date_from=d0, date_to=d1)
        row_left = collector.max_rows - len(collector.citations)
        if row_left <= 0:
            return (f"本次提问的逐条证据预算（{collector.max_rows} 条）已用完，请直接基于已有证据回答；"
                    "若需覆盖更多内容，请改用 summarize_range 或缩小时间范围。")
        asked = min(int(args.get("limit") or 100), int(cfg["max_messages_per_ask"]), row_left)
        limit = max(1, asked)
        rows = _fetch_rows(conn, group_id=gid, keyword=keyword, sender_id=sender_id,
                           date_from=d0, date_to=d1, limit=limit, offset=offset)
    elif name == "search_messages":
        kw = (args.get("keyword") or "").strip()[:MAX_KEYWORD]
        if not kw:
            raise ToolError("请提供检索关键词")
        gid = (args.get("group_id") or "").strip() or None
        if gid and gid not in groups:
            raise ToolError(f"无效的群 ID：{gid}")
        limit = min(int(args.get("limit") or 50), 100,
                    collector.max_rows - len(collector.citations))
        if limit <= 0:
            return "证据预算已用完，请直接根据已有证据回答。"
        rows = _fetch_fts(conn, kw, group_id=gid, date_from=d0, date_to=d1, limit=limit)
    else:
        raise ToolError(f"不允许的工具：{name}")

    trunc_before = collector.truncated
    before = len(collector.citations)
    for r in rows:
        collector.add(r, groups.get(str(r["group_id"]), "未知群"), r["display_name"])
    n = len(collector.citations) - before
    if n == 0:
        if name == "query_messages" and total and offset >= total:
            return f"已到末尾：该范围共 {total} 条非系统消息，没有更早的消息了。"
        return "没有找到符合条件的非系统消息，请放宽条件或换关键词。"
    body = "\n".join(f"[{c['n']}] {c['time']} | {c['group_name']} | {c['sender']}：{c['text']}"
                     for c in collector.citations[before:])
    if name != "query_messages":
        out = f"找到 {n} 条聊天记录，编号 [{before + 1}] 到 [{len(collector.citations)}]：\n{body}"
        if collector.truncated and not trunc_before:
            out += "\n注意：结果已达本次提问的逐条证据预算上限，仅展示部分消息，回答时请说明覆盖范围。"
        return out
    tail = [f"（该范围共 {total} 条非系统消息；本次返回较新的第 {offset + 1}~{offset + n} 条）"]
    older = total - offset - n
    if older > 0:
        tail.append(f"还有 {older} 条更早的消息未读，可用 offset={offset + n} 继续读取。")
    row_left_after = collector.max_rows - len(collector.citations)
    char_left = max(0, collector.max_chars - collector.used_chars)
    if n < asked or (collector.truncated and not trunc_before):
        tail.append(
            f"注意：受本次提问的逐条证据预算限制（上限 {collector.max_rows} 条 / "
            f"{collector.max_chars} 字符），请求的 {asked} 条只放入了 {n} 条；"
            f"剩余预算 {row_left_after} 条 / {char_left} 字符。"
            "不要声称已读取全部消息，回答时请说明覆盖范围；如需覆盖全部内容请改用 summarize_range。")
    elif row_left_after <= 0 or char_left <= 0:
        tail.append(f"本次提问的逐条证据预算已用完（剩余 {row_left_after} 条 / {char_left} 字符），"
                    "请基于已有证据回答并说明覆盖范围；如需覆盖全部内容请改用 summarize_range。")
    else:
        tail.append(f"本次提问剩余可读预算：{row_left_after} 条 / {char_left} 字符。")
    return (f"找到 {n} 条聊天记录，编号 [{before + 1}] 到 [{len(collector.citations)}]：\n"
            f"{body}\n" + "\n".join(tail))


def scope_preview(conn, cfg, group_id, days=30):
    """费用预估：按当前群最近 N 天统计待分析量与预计 token。"""
    groups = _valid_groups(conn)
    gid = (group_id or "").strip()
    if gid and gid not in groups:
        return {"ok": False, "error": "无效的会话"}
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = _fetch_rows(conn, group_id=gid or None, date_from=since,
                       limit=int(cfg["max_messages_per_ask"]))
    chars = sum(len(_clean_text(r["content"])) + 40 for r in rows)
    est_tokens = int(chars / 1.5) + 600
    return {
        "ok": True,
        "group_name": groups.get(gid, "全部群"),
        "days": days,
        "messages": len(rows),
        "chars": chars,
        "est_tokens": est_tokens,
        "high": est_tokens > 12000,
    }
