# -*- coding: utf-8 -*-
"""右侧 AI Agent 的只读工具集。

安全边界：
- 只有白名单三个只读工具，全部参数化 SQL，不接受模型传入的任意 SQL；
- 统一复用 store.NOT_SYS_SQL 与 display_name_sql，系统提示不进证据、昵称口径与界面一致；
- 每条证据带 [n] 编号并保存 mid 映射，前端只把真实存在的编号渲染为可点击引用。
"""

import re
from datetime import date, timedelta

import store

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "query_messages",
            "description": "按群、时间、发送人或关键词读取聊天消息（按时间正序）。用于总结、梳理讨论、查看某人发言。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群/会话 ID，从 list_groups 或当前会话获取"},
                    "date_from": {"type": "string", "description": "起始日期 YYYY-MM-DD，可省略"},
                    "date_to": {"type": "string", "description": "结束日期 YYYY-MM-DD，可省略"},
                    "sender_id": {"type": "string", "description": "发送者 uid，可省略"},
                    "keyword": {"type": "string", "description": "正文包含的词，可省略"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 60，上限由配置决定"},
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
                            "回答「谁说话最多」「本月/某天发了多少条」「每天消息数」等统计问题时必须优先使用，"
                            "不要靠 query_messages 抽样逐条数数。「本月」指当月 1 日到今天。"),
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


def _fetch_rows(conn, group_id=None, keyword=None, sender_id=None,
                date_from=None, date_to=None, limit=60):
    """统一底层查询：系统提示过滤、JOIN 显示名、mid 数值倒序。"""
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
    sql += " ORDER BY CAST(m.msg_key AS INTEGER) DESC LIMIT ?"
    params.append(int(limit))
    # 取回的是最新 N 条，翻转成时间正序便于模型理解对话
    return list(reversed(conn.execute(sql, params).fetchall()))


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
    return "\n".join(lines)


def run_tool(conn, name, args, collector, cfg):
    """执行白名单工具，返回给模型的简明文本结果。"""
    args = args if isinstance(args, dict) else {}
    groups = _valid_groups(conn)
    if name == "message_stats":
        return _stats_query(conn, args, groups)
    d0, d1 = _date_range(args.get("date_from"), args.get("date_to"))

    if name == "query_messages":
        gid = str(args.get("group_id") or "").strip()
        if not gid or gid not in groups:
            raise ToolError(f"无效的群 ID：{gid or '空'}")
        limit = min(int(args.get("limit") or 60), int(cfg["max_messages_per_ask"]),
                    collector.max_rows - len(collector.citations))
        if limit <= 0:
            return "证据预算已用完，请直接根据已有证据回答。"
        rows = _fetch_rows(conn, group_id=gid,
                           keyword=(args.get("keyword") or "").strip() or None,
                           sender_id=(args.get("sender_id") or "").strip() or None,
                           date_from=d0, date_to=d1, limit=limit)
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

    before = len(collector.citations)
    for r in rows:
        collector.add(r, groups.get(str(r["group_id"]), "未知群"), r["display_name"])
    n = len(collector.citations) - before
    if n == 0:
        return "没有找到符合条件的非系统消息，请放宽条件或换关键词。"
    return f"找到 {n} 条聊天记录，编号 [{before + 1}] 到 [{len(collector.citations)}]：\n" \
           + "\n".join(f"[{c['n']}] {c['time']} | {c['group_name']} | {c['sender']}：{c['text']}"
                       for c in collector.citations[before:])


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
