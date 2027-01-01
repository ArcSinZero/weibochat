# -*- coding: utf-8 -*-
"""右侧 AI Agent 的只读工具集。

安全边界：
- 只有白名单只读工具，全部参数化 SQL，不接受模型传入的任意 SQL；
- 统一复用 store.NOT_SYS_SQL 与 display_name_sql，系统提示不进证据、昵称口径与界面一致；
- 每条证据带 [n] 编号并保存 mid 映射，前端只把真实存在的编号渲染为可点击引用；
- 统计与目录类工具只返回聚合结果，不返回本地文件路径、凭证或同步游标；
- summarize_range 对全量消息分块调用模型提炼要点（map-reduce），并为每段登记少量真实代表消息供 [编号] 点击引用。
"""

import re
from datetime import date, datetime, timedelta

import ai_llm
import store

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "query_messages",
            "description": ("按群、时间、发送人或关键词读取聊天消息（按时间正序），用于查看原文与引用证据。"
                            "结果会告知该范围总条数与本次可读预算；还有更早消息时，"
                            "可带 offset 继续读取（offset=已读条数）。"
                            "适合逐条查看或定位具体消息；一次性覆盖大量消息做摘要可用 summarize_range。"),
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
            "description": ("按群与日期范围对非系统消息做分块摘要（map-reduce）：300 条以内一次请求完成，"
                            "超过 300 条按每 300 条一段逐段提炼（最多 10 段 = 3000 条，超出会明确告知未覆盖条数），"
                            "同时为每段挑出少量真实代表性消息并登记为可点击的 [编号] 引用。"
                            "适合日报、总结、「错过了哪些重要讨论」等需要覆盖大量消息的语义问题。"),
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
            "description": ("全量精确统计非系统消息的条数与排行（SQL 聚合，不受逐条读取上限影响），"
                            "不含消息正文。可按发送者、日期、月份、群、小时或星期分组，"
                            "支持 sender_id 指定单人（如「我在群里的发言数」）及按时间升序/降序；"
                            "「本月」指当月 1 日到今天。涉及讨论内容、观点或事件时，"
                            "可配合 query_messages / search_messages / summarize_range 读取原文。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "限定群 ID，省略则统计全部群"},
                    "sender_id": {"type": "string", "description": "限定发送者 uid，如统计某人在群里的发言数"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
                    "by": {"type": "string",
                           "enum": ["sender", "day", "month", "group", "hour", "weekday"],
                           "description": "分组维度：sender=按人排行（默认），day=按天，month=按月，group=按群，hour=按小时，weekday=按星期"},
                    "order": {"type": "string", "enum": ["desc", "asc", "time_asc", "time_desc"],
                              "description": "排序：desc=按条数降序（默认），asc=按条数升序，time_asc/time_desc=按时间维度从早到晚/从晚到早（仅 day/month/hour/weekday）"},
                    "limit": {"type": "integer", "description": "返回前几条，默认 10，上限 100"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_conversations",
            "description": ("列出本地保存的会话目录（群聊/单聊）及其 ID、消息数、成员数、最后活跃日期；"
                            "可按名称搜索或按活跃度/消息数/名称排序。适合回答「有哪些群」「找某个群的 ID」。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "按会话名称模糊筛选，可省略"},
                    "kind": {"type": "string", "enum": ["group", "user"],
                             "description": "会话类型：group=群聊，user=单聊，省略则全部"},
                    "sort": {"type": "string", "enum": ["active", "messages", "name"],
                             "description": "排序：active=最后活跃（默认），messages=消息数，name=名称"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 40，上限 100"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_members",
            "description": ("列出某会话里的发言人目录：uid、显示名、微博昵称、备注与本地发言条数；"
                            "可按名字/备注/uid 搜索。适合回答「群里有哪些人」「某人的 uid 是什么」。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群/会话 ID"},
                    "keyword": {"type": "string", "description": "按显示名、微博昵称、备注或 uid 模糊筛选，可省略"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 50，上限 100"},
                },
                "required": ["group_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_context",
            "description": ("按消息 mid 或时间定位一条锚点消息，读取它前后各若干条非系统消息"
                            "（按时间正序，登记真实可点击 [编号]）。适合回答「这条消息前后聊了什么」"
                            "「当时几点附近说了什么」；需要精确时间范围全文时用 query_messages。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群/会话 ID"},
                    "mid": {"type": "string", "description": "锚点消息 mid（msg_key），与 time_str 二选一"},
                    "time_str": {"type": "string", "description": "锚点时间，如 2026-11-26 14:20（定位不早于该时间的最近一条），与 mid 二选一"},
                    "around": {"type": "integer", "description": "前后各取条数，默认 8，上限 30"},
                },
                "required": ["group_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "media_stats",
            "description": ("按群与日期统计消息的内容类型分布（纯文本、图片、视频、动画表情、文件、"
                            "链接卡片及含链接消息）与占比，不含正文与本地文件路径。"
                            "适合回答「群里发过多少图/视频/文件」「链接多不多」。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "限定群 ID，省略则统计全部群"},
                    "sender_id": {"type": "string", "description": "限定发送者 uid，可省略"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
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
SUMMARIZE_REP_MAX = 12

_REP_MARK_RE = re.compile(r"⟨(\d+)⟩")

_SUMMARY_SYSTEM = (
    "你是聊天记录分块摘要助手。请客观提炼给定聊天片段的核心内容：主要话题、"
    "关键事实与结论、重要观点或分歧、值得注意的发言，用简洁的中文分点列出（不超过 220 字）。"
    "每条消息前有 ⟨编号⟩ 标记；请自行判断哪些消息最有代表价值、信息含量最高，"
    "在要点中用 ⟨编号⟩ 标出出处（每段 3~12 条，宁缺毋滥）。"
    "不要编造片段中没有的信息或编号，不要写「以下」「综上」等套话。"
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
                date_from=None, date_to=None, limit=100, offset=0,
                asc=False, before_mid=None, after_mid=None):
    """统一底层查询：系统提示过滤、JOIN 显示名、mid 数值排序；offset 从最新往前跳过。

    默认取最新 N 条再翻转为时间正序；asc=True 直接按 mid 升序取最早的 N 条。
    """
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
    if before_mid is not None:
        sql += " AND CAST(m.msg_key AS INTEGER) < ?"
        params.append(int(before_mid))
    if after_mid is not None:
        sql += " AND CAST(m.msg_key AS INTEGER) > ?"
        params.append(int(after_mid))
    sql += (" ORDER BY CAST(m.msg_key AS INTEGER) "
            + ("ASC" if asc else "DESC") + " LIMIT ? OFFSET ?")
    params.extend([int(limit), max(0, int(offset))])
    rows = conn.execute(sql, params).fetchall()
    return rows if asc else list(reversed(rows))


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


_WEEKDAYS = ("周日", "周一", "周二", "周三", "周四", "周五", "周六")
_TIME_DIMS = {"day", "month", "hour", "weekday"}


def _stats_query(conn, args, groups):
    """全量 SQL 聚合统计，不占 EvidenceCollector 的逐条证据预算。"""
    d0, d1 = _date_range(args.get("date_from"), args.get("date_to"), MAX_STATS_DAYS)
    gid = str(args.get("group_id") or "").strip() or None
    if gid and gid not in groups:
        raise ToolError(f"无效的群 ID：{gid}")
    sender_id = str(args.get("sender_id") or "").strip() or None
    by = str(args.get("by") or "sender").strip().lower()
    if by not in ("sender", "day", "month", "group", "hour", "weekday"):
        raise ToolError("by 只能是 sender / day / month / group / hour / weekday")
    order = str(args.get("order") or "desc").strip().lower()
    if order not in ("desc", "asc", "time_asc", "time_desc"):
        raise ToolError("order 只能是 desc / asc / time_asc / time_desc")
    if order in ("time_asc", "time_desc") and by not in _TIME_DIMS:
        raise ToolError("time_asc / time_desc 只适用于 day / month / hour / weekday")
    try:
        limit = max(1, min(int(args.get("limit") or 10), 100))
    except (TypeError, ValueError):
        limit = 10
    where = [store.NOT_SYS_SQL]
    params = []
    if gid:
        where.append("m.group_id = ?")
        params.append(gid)
    if sender_id:
        where.append("m.sender_id = ?")
        params.append(sender_id)
    if d0:
        where.append("m.time_str >= ?")
        params.append(d0)
    if d1:
        where.append("m.time_str <= ?")
        params.append(d1 + "~")
    w = " AND ".join(where)
    name_expr = store.display_name_sql(conn)
    exprs = {
        "sender": (name_expr, "发送者"),
        "day": ("substr(m.time_str, 1, 10)", "日期"),
        "month": ("substr(m.time_str, 1, 7)", "月份"),
        "group": ("m.group_id", "群"),
        "hour": ("substr(m.time_str, 12, 2)", "小时"),
        "weekday": ("CAST(strftime('%w', substr(m.time_str, 1, 10)) AS INTEGER)", "星期"),
    }
    expr, label = exprs[by]
    if by in _TIME_DIMS and order in ("time_asc", "time_desc"):
        sort = "k " + ("ASC" if order == "time_asc" else "DESC")
    elif order == "asc":
        sort = "c ASC, k ASC"
    else:
        sort = "c DESC, k ASC"
    total = conn.execute(
        f"SELECT COUNT(*) AS c {store.MSG_FROM} WHERE {w}", params).fetchone()["c"]
    rows = conn.execute(
        f"SELECT {expr} AS k, COUNT(*) AS c {store.MSG_FROM} WHERE {w} "
        f"GROUP BY k ORDER BY {sort} LIMIT ?", params + [limit]).fetchall()
    group_total = conn.execute(
        f"SELECT COUNT(*) AS c FROM (SELECT 1 {store.MSG_FROM} WHERE {w} GROUP BY {expr})",
        params).fetchone()["c"]
    scope = "全部群" if not gid else f"群「{groups[gid]}」"
    who = "" if not sender_id else f"，发送者 uid={sender_id}"
    rng = f"{d0 or '最早'} ~ {d1 or '最新'}"
    order_cn = {"desc": "按条数降序", "asc": "按条数升序",
                "time_asc": "按时间从早到晚", "time_desc": "按时间从晚到早"}[order]
    lines = [f"统计范围：{scope}{who}，日期 {rng}，非系统消息共 {total} 条。",
             f"按{label}分组（{order_cn}，共 {group_total} 组，展示 {len(rows)} 组）："]
    for i, r in enumerate(rows, 1):
        k = r["k"]
        if by == "group":
            k = f"{groups.get(str(k), '未知群')}（{k}）"
        elif by == "weekday":
            try:
                k = _WEEKDAYS[int(k)]
            except (TypeError, ValueError):
                k = "未知"
        elif by == "hour":
            k = f"{int(k):02d}:00" if k is not None and str(k).isdigit() else "未知"
        lines.append(f"{i}. {k}：{r['c']} 条")
    if not rows:
        lines.append("（该范围内没有非系统消息）")
    lines.append("注：以上仅为条数统计，不含消息内容，且「1. / 2.」是排名序号不是证据编号；"
                 "需要消息内容时可用 query_messages / search_messages / get_context / "
                 "summarize_range 读取原文。")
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
        body_lines, shown, used = [], [], 0
        for idx, r in enumerate(rows, 1):
            line = (f"⟨{idx}⟩ {r['time_str'] or ''} | "
                    f"{r['display_name'] or '未知成员'}：{_clean_text(r['content'], 200)}")
            if used + len(line) > SUMMARIZE_BLOCK_CHARS:
                body_lines.append("（本段消息过长，后面部分已截断）")
                break
            body_lines.append(line)
            shown.append((idx, r))
            used += len(line)
        focus_line = f"重点关注：{focus}。\n" if focus else ""
        user_prompt = (f"以下是群「{gname}」{rng} 聊天记录的第 {i + 1}/{chunks} 段"
                       f"（第 {offset + 1}~{offset + len(rows)} 条 / 共 {total} 条）。\n"
                       f"{focus_line}请提炼本段要点，并用 ⟨编号⟩ 标出你挑选的最有代表价值的消息：\n"
                       + "\n".join(body_lines))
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
        # 由模型从本段原文中自行挑选代表性消息；标记只在摘要阶段存在，
        # 这里换成 EvidenceCollector 登记的全局 [编号]，保证每条引用都能点回真实消息
        by_idx = dict(shown)
        picked = []
        for m in _REP_MARK_RE.finditer(summary):
            k = int(m.group(1))
            if k in by_idx and k not in picked:
                picked.append(k)
        if not picked and shown:
            # 模型没给标记时按规则保底挑几条，避免日报完全没有可点击引用
            fb = _pick_representative_rows([r for _, r in shown], min(3, len(shown)))
            id_to_idx = {id(r): k for k, r in shown}
            picked = [id_to_idx[id(r)] for r in fb if id(r) in id_to_idx]
        local_to_global = {}
        for k in picked[:SUMMARIZE_REP_MAX]:
            r = by_idx[k]
            if collector is not None and collector.add(r, gname, r["display_name"]):
                c = collector.citations[-1]
                local_to_global[k] = c["n"]
                rep_line = f"[{c['n']}] {c['time']} | {c['sender']}：{c['text']}"
                rep_lines.append(rep_line)
        if local_to_global:
            summary = _REP_MARK_RE.sub(
                lambda m: (f"[{local_to_global[int(m.group(1))]}]"
                           if int(m.group(1)) in local_to_global else ""),
                summary)
        else:
            summary = _REP_MARK_RE.sub("", summary)
        lines.append(f"【第 {i + 1} 段：第 {offset + 1}~{offset + len(rows)} 条，{t0} ~ {t1}】")
        lines.append(summary)
    if rep_lines:
        lines.append("可点击引用的真实消息 [编号]（由模型从各段原文中挑选，回答中只能引用下列编号）：\n"
                     + "\n".join(rep_lines))
    lines.append("注：以上为分块摘要，[编号] 均来自上述真实消息，且由模型按信息价值自行挑选；"
                 "如需更多引用可用 query_messages / search_messages / get_context 读取原文，"
                 "回答时请写明覆盖范围。")
    return "\n".join(lines)


def _list_conversations(conn, args, groups):
    """会话目录：名称搜索、类型过滤、按活跃/消息数/名称排序。"""
    kw = (args.get("keyword") or "").strip()[:MAX_KEYWORD].lower()
    kind = str(args.get("kind") or "").strip().lower()
    if kind and kind not in ("group", "user"):
        raise ToolError("kind 只能是 group / user")
    sort = str(args.get("sort") or "active").strip().lower()
    if sort not in ("active", "messages", "name"):
        raise ToolError("sort 只能是 active / messages / name")
    try:
        limit = max(1, min(int(args.get("limit") or 40), 100))
    except (TypeError, ValueError):
        limit = 40
    cnts = dict(conn.execute(
        f"SELECT m.group_id, COUNT(*) AS c FROM messages m "
        f"WHERE {store.NOT_SYS_SQL} GROUP BY m.group_id").fetchall())
    rows = [r for r in store.list_groups(conn)
            if (not kind or (r["kind"] or "group") == kind)
            and (not kw or kw in str(r["name"] or "").lower())]
    if sort == "messages":
        rows.sort(key=lambda r: -(cnts.get(r["group_id"], 0)))
    elif sort == "name":
        rows.sort(key=lambda r: str(r["name"] or ""))
    total = len(rows)
    rows = rows[:limit]
    lines = [f"本地会话共 {total} 个，展示 {len(rows)} 个（消息数为非系统消息）："]
    for r in rows:
        kind_cn = "单聊" if (r["kind"] or "group") == "user" else "群聊"
        try:
            last_str = (datetime.fromtimestamp(float(r["last_msg_at"] or 0))
                        .strftime("%Y-%m-%d") if r["last_msg_at"] else "无")
        except (TypeError, ValueError, OSError, OverflowError):
            last_str = "无"
        lines.append(
            f"- {r['group_id']} | {r['name']} | {kind_cn} | "
            f"非系统消息 {cnts.get(r['group_id'], 0)} 条"
            + (f" | 成员 {r['member_count']} 人" if r["member_count"] else "")
            + f" | 最后活跃 {last_str}")
    if not rows:
        lines.append("（没有符合条件的会话）")
    return "\n".join(lines)


def _list_members(conn, args, groups):
    """某群发言人目录：uid、显示名、微博昵称、备注与发言条数。"""
    gid = str(args.get("group_id") or "").strip()
    if not gid or gid not in groups:
        raise ToolError(f"无效的群 ID：{gid or '空'}")
    kw = (args.get("keyword") or "").strip()[:MAX_KEYWORD].lower()
    try:
        limit = max(1, min(int(args.get("limit") or 50), 100))
    except (TypeError, ValueError):
        limit = 50
    rows = conn.execute(
        f"SELECT m.sender_id AS uid, {store.display_name_sql(conn)} AS name, "
        "MAX(u.screen_name) AS screen_name, MAX(u.remark) AS remark, "
        f"COUNT(*) AS cnt {store.MSG_FROM} "
        f"WHERE m.group_id = ? AND {store.NOT_SYS_SQL} "
        "AND m.sender_id IS NOT NULL AND m.sender_id <> '' "
        "GROUP BY m.sender_id ORDER BY cnt DESC, m.sender_id",
        (gid,)).fetchall()
    if kw:
        rows = [r for r in rows if any(
            kw in str(v or "").lower()
            for v in (r["name"], r["screen_name"], r["remark"], r["uid"]))]
    total = len(rows)
    rows = rows[:limit]
    lines = [f"群「{groups[gid]}」共 {total} 位发言人（按非系统消息条数倒序，展示 {len(rows)} 位）："]
    for r in rows:
        lines.append(
            f"- uid={r['uid']} | {r['name']} | 微博昵称={r['screen_name'] or '无'}"
            f" | 备注={r['remark'] or '无'} | 发言 {r['cnt']} 条")
    if not rows:
        lines.append("（没有符合条件的发言人）")
    return "\n".join(lines)


def _get_context(conn, args, groups, collector):
    """按 mid 或时间定位锚点，读取前后各 around 条并登记可点击 [编号]。"""
    gid = str(args.get("group_id") or "").strip()
    if not gid or gid not in groups:
        raise ToolError(f"无效的群 ID：{gid or '空'}")
    mid = str(args.get("mid") or "").strip()
    at = str(args.get("time_str") or "").strip()
    if not mid and not at:
        raise ToolError("请提供 mid 或 time_str 之一")
    try:
        around = max(1, min(int(args.get("around") or 8), 30))
    except (TypeError, ValueError):
        around = 8
    where = [store.NOT_SYS_SQL, "m.group_id = ?"]
    params = [gid]
    if mid:
        try:
            amid = int(mid)
        except ValueError:
            raise ToolError("mid 应为数字消息 ID")
        where.append("CAST(m.msg_key AS INTEGER) = ?")
        params.append(amid)
        order = "ASC"
    else:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?", at):
            raise ToolError("time_str 格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM")
        at = at.replace("T", " ")
        where.append("m.time_str >= ?")
        params.append(at)
        order = "ASC"
    anchor = conn.execute(
        f"SELECT m.msg_key, m.time_str {store.MSG_FROM} "
        f"WHERE {' AND '.join(where)} ORDER BY CAST(m.msg_key AS INTEGER) {order} LIMIT 1",
        params).fetchone()
    if not anchor:
        return f"群「{groups[gid]}」中未定位到锚点消息（{mid or at}）。"
    amid = int(anchor["msg_key"])
    before = _fetch_rows(conn, group_id=gid, limit=around, before_mid=amid)
    after = _fetch_rows(conn, group_id=gid, limit=around, after_mid=amid, asc=True)
    target = _fetch_rows(conn, group_id=gid, limit=1, before_mid=amid + 1, after_mid=amid - 1)
    rows = before + target + after
    gname = groups[gid]
    start = len(collector.citations)
    trunc = collector.truncated
    for r in rows:
        collector.add(r, gname, r["display_name"])
    n = len(collector.citations) - start
    if n == 0:
        return "本次提问的逐条证据预算已用完，请直接基于已有证据回答。"
    body = "\n".join(
        f"[{c['n']}] {c['time']} | {c['sender']}：{c['text']}"
        for c in collector.citations[start:])
    out = (f"锚点 mid={amid}（{anchor['time_str'] or ''}）前后各最多 {around} 条非系统消息，"
           f"实际返回 {n} 条，编号 [{start + 1}]..[{len(collector.citations)}]：\n{body}")
    if collector.truncated and not trunc:
        out += "\n注意：已达本次提问的证据预算，部分上下文未展示，回答时请说明覆盖范围。"
    return out


_MEDIA_LABELS = {1: "图片", 5: "文件", 10: "视频", 15: "动画表情",
                 13: "链接卡片", 14: "链接卡片", 17: "链接卡片"}


def _media_stats(conn, args, groups):
    """按群/日期/发送者统计内容类型分布与占比，不返回正文与本地路径。"""
    d0, d1 = _date_range(args.get("date_from"), args.get("date_to"), MAX_STATS_DAYS)
    gid = str(args.get("group_id") or "").strip() or None
    if gid and gid not in groups:
        raise ToolError(f"无效的群 ID：{gid}")
    sender_id = str(args.get("sender_id") or "").strip() or None
    where = [store.NOT_SYS_SQL]
    params = []
    if gid:
        where.append("m.group_id = ?")
        params.append(gid)
    if sender_id:
        where.append("m.sender_id = ?")
        params.append(sender_id)
    if d0:
        where.append("m.time_str >= ?")
        params.append(d0)
    if d1:
        where.append("m.time_str <= ?")
        params.append(d1 + "~")
    w = " AND ".join(where)
    rows = conn.execute(
        f"SELECT COALESCE(m.media_type, 0) AS mt, COUNT(*) AS c FROM messages m "
        f"WHERE {w} GROUP BY mt ORDER BY c DESC", params).fetchall()
    total = sum(r["c"] for r in rows)
    link_cnt = conn.execute(
        f"SELECT COUNT(*) AS c FROM messages m WHERE {w} "
        "AND (m.content LIKE '%http%' OR m.content LIKE '%t.cn%')", params).fetchone()["c"]
    scope = "全部群" if not gid else f"群「{groups[gid]}」"
    who = "" if not sender_id else f"，发送者 uid={sender_id}"
    rng = f"{d0 or '最早'} ~ {d1 or '最新'}"
    lines = [f"统计范围：{scope}{who}，日期 {rng}，非系统消息共 {total} 条。",
             "内容类型分布："]
    for r in rows:
        mt, c = int(r["mt"]), r["c"]
        label = "纯文本" if mt == 0 else _MEDIA_LABELS.get(mt, f"其他媒体({mt})")
        lines.append(f"- {label}：{c} 条（{c * 100.0 / total:.1f}%）" if total else f"- {label}：{c} 条")
    lines.append(f"- 含链接的消息（正文含 http / t.cn，可与上方重叠）：{link_cnt} 条"
                 + (f"（{link_cnt * 100.0 / total:.1f}%）" if total else ""))
    lines.append("注：以上仅统计条数与占比，不含消息正文与本地文件路径。")
    return "\n".join(lines)


def run_tool(conn, name, args, collector, cfg, usage_out=None, cancel=None):
    """执行白名单工具，返回给模型的简明文本结果。"""
    args = args if isinstance(args, dict) else {}
    groups = _valid_groups(conn)
    if name == "message_stats":
        return _stats_query(conn, args, groups)
    if name == "list_conversations":
        return _list_conversations(conn, args, groups)
    if name == "list_members":
        return _list_members(conn, args, groups)
    if name == "media_stats":
        return _media_stats(conn, args, groups)
    if name == "get_context":
        return _get_context(conn, args, groups, collector)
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
