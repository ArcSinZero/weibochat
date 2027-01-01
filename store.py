"""SQLite 存储层：消息、会话快照、用户昵称/备注、同步游标。

设计参考网页版的数据模型：
- 会话列表一次就能拿到「最后一条消息 + 未读数」（groups 里的 last_* / unread 快照）
- 昵称与备注独立成 users / group_members，消息里只留 uid，显示时再拼
- 消息的 type / media_type / sub_type 提成独立列，便于按类型过滤
- 每个群的同步位置单独记在 sync_state（含服务端给的已读位置 last_read_mid）
"""

import bisect
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from paths import data_dir  # noqa: E402

DB_PATH = data_dir() / "chat.db"
SCHEMA_VERSION = 4

# 显示名方式（用户可在设置里切换，存 meta.name_mode）：
#   both   —— 群昵称(微博昵称)，与微博网页端一致（默认）
#   group  —— 只显示群昵称，没设群昵称时回退微博昵称
#   weibo  —— 只显示微博昵称，忽略群昵称
# 任一方式在对应字段缺失时都回退到 备注 > 微博昵称 > 消息快照 > 未知成员。
NAME_MODES = ("both", "group", "weibo")

# 三种模式各自的 SQL 表达式（引用 gm.nick / u.remark / u.screen_name / m.sender）
_NAME_EXPR = {
    "both": (
        "CASE "
        "WHEN NULLIF(gm.nick, '') IS NOT NULL "
        "     AND NULLIF(u.screen_name, '') IS NOT NULL "
        "     AND gm.nick <> u.screen_name "
        "     THEN gm.nick || '(' || u.screen_name || ')' "
        "ELSE COALESCE(NULLIF(gm.nick, ''), NULLIF(u.remark, ''), "
        "             NULLIF(u.screen_name, ''), NULLIF(m.sender, ''), '未知成员') "
        "END"
    ),
    "group": (
        "COALESCE(NULLIF(gm.nick, ''), NULLIF(u.remark, ''), "
        "         NULLIF(u.screen_name, ''), NULLIF(m.sender, ''), '未知成员')"
    ),
    "weibo": (
        "COALESCE(NULLIF(u.screen_name, ''), NULLIF(u.remark, ''), "
        "         NULLIF(gm.nick, ''), NULLIF(m.sender, ''), '未知成员')"
    ),
}

# 显示名偏好读缓存：为避免每条消息查询都 SELECT meta，按 conn 对应的值缓存一次；
# set_name_mode 会清掉它和 _quote_idx_cache。key 用 id(conn) 不可靠（连接会新建），
# 所以直接缓存「上次读到的模式」，配合一个小 expedite：meta 很少变，切换时显式清。
_name_mode_cache = {"v": None}


def get_name_mode(conn):
    try:
        v = _name_mode_cache["v"]
        if v in NAME_MODES:
            return v
        v = get_meta(conn, "name_mode", "both")
    except Exception:
        return "both"
    if v not in NAME_MODES:
        v = "both"
    _name_mode_cache["v"] = v
    return v


def set_name_mode(conn, mode):
    if mode not in NAME_MODES:
        raise ValueError(f"name_mode 只能是 {' / '.join(NAME_MODES)}")
    set_meta(conn, "name_mode", mode)
    _name_mode_cache["v"] = mode
    _quote_idx_cache.clear()   # 引用索引里存了显示名，切换后重建
    return mode


def display_name_sql(conn):
    """按当前偏好返回显示名的 SQL 表达式片段（供各查询 f-string 嵌入）。"""
    return _NAME_EXPR[get_name_mode(conn)]

# 消息 JOIN 昵称表的公共片段
MSG_FROM = ("FROM messages m "
            "LEFT JOIN users u ON u.uid = m.sender_id "
            "LEFT JOIN group_members gm ON gm.gid = m.group_id AND gm.uid = m.sender_id")

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    group_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    member_count INTEGER,
    last_synced_at TEXT,
    last_mid TEXT,
    last_msg_at REAL,
    last_preview TEXT,
    unread INTEGER DEFAULT 0,
    read_mid TEXT,             -- 本地已读游标：未读 = msg_key > read_mid 的非系统消息
    begin_mid TEXT,
    owner TEXT,
    create_time INTEGER,
    kind TEXT DEFAULT 'group'
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    msg_key TEXT NOT NULL,
    sender TEXT,
    sender_id TEXT,
    content TEXT,
    time_str TEXT,
    sort_ts REAL,
    extra TEXT,
    type INTEGER,
    media_type INTEGER,
    sub_type INTEGER,
    recall INTEGER DEFAULT 0,
    ref_mid TEXT,
    fids TEXT,
    media_url TEXT,
    cover_fid TEXT,
    UNIQUE(group_id, msg_key)
);
CREATE INDEX IF NOT EXISTS idx_msg_group_time ON messages(group_id, sort_ts);
CREATE INDEX IF NOT EXISTS idx_msg_sender ON messages(group_id, sender_id);
-- 未读游标按数值 mid 比较，表达式索引避免每次全表扫消息
CREATE INDEX IF NOT EXISTS idx_msg_group_midnum ON messages(group_id, CAST(msg_key AS INTEGER));
CREATE TABLE IF NOT EXISTS media (
    fid TEXT PRIMARY KEY,
    gid TEXT,
    ext TEXT,
    bytes INTEGER,
    ratio REAL,
    path TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS users (
    uid TEXT PRIMARY KEY,
    screen_name TEXT,
    remark TEXT,
    remark_py TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS group_members (
    gid TEXT NOT NULL,
    uid TEXT NOT NULL,
    nick TEXT,
    updated_at TEXT,
    PRIMARY KEY (gid, uid)
);
CREATE TABLE IF NOT EXISTS sync_state (
    gid TEXT PRIMARY KEY,
    last_synced_mid TEXT,
    oldest_mid TEXT,
    begin_mid TEXT,
    last_read_mid TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
-- 原地撤回标记：微博撤回的另一种形态——服务端把原消息 mid 的本体直接改写成
-- 344 提示（不产生独立提示、原文消失）。同步时发现「同 mid 库里是原文、
-- 服务端返回 344」就记到这里；库里保留原文，前端按「原文+删除线」渲染。
CREATE TABLE IF NOT EXISTS revoked_local (
    group_id TEXT NOT NULL,
    msg_key TEXT NOT NULL,
    PRIMARY KEY (group_id, msg_key)
);
CREATE INDEX IF NOT EXISTS idx_members_uid ON group_members(uid);

-- 聊天内容中文检索：FTS5 trigram 外部内容表，触发器随 messages 新增同步维护。
-- upsert_message 用 ON CONFLICT DO NOTHING，只有真正新增才触发 AFTER INSERT。
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content, content='messages', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;

-- 右侧 AI 分析的会话历史与摘要缓存（纯本地，登出清空时一并删除）
CREATE TABLE IF NOT EXISTS ai_sessions (
    id TEXT PRIMARY KEY,
    title TEXT,
    scope TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS ai_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    role TEXT,
    content TEXT,
    citations TEXT,
    tool_log TEXT,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_ai_turns_session ON ai_turns(session_id, id);
CREATE TABLE IF NOT EXISTS ai_summary_cache (
    cache_key TEXT PRIMARY KEY,
    summary TEXT,
    model TEXT,
    max_mid INTEGER,
    created_at REAL
);
"""

_MISSING_MSG_COLS = (
    ("type", "INTEGER"), ("media_type", "INTEGER"), ("sub_type", "INTEGER"),
    ("recall", "INTEGER DEFAULT 0"), ("ref_mid", "TEXT"), ("fids", "TEXT"),
    ("media_url", "TEXT"),      # 动画表情直链（wx*.sinaimg.cn），非 fid 渠道
    ("cover_fid", "TEXT"),      # 视频封面 fid（media_type 10）
)
_MISSING_GROUP_COLS = (
    ("last_mid", "TEXT"), ("last_msg_at", "REAL"), ("last_preview", "TEXT"),
    ("unread", "INTEGER DEFAULT 0"), ("read_mid", "TEXT"),
    ("begin_mid", "TEXT"), ("owner", "TEXT"),
    ("create_time", "INTEGER"),
    # 会话类型：group=群聊 / user=单聊（含官方账号推送）。老库默认全是群聊
    ("kind", "TEXT DEFAULT 'group'"),
)


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    # 同步线程与实时推送线程会并发写入，等锁而不是直接报错
    conn.execute("PRAGMA busy_timeout=8000")
    conn.executescript(BASE_SCHEMA)
    _migrate(conn)
    return conn


# ---------- 迁移 ----------

def _has_col(conn, table, col):
    return col in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn):
    """给旧库补列并回填；幂等，重复调用无副作用。"""
    for name, ddl in _MISSING_MSG_COLS:
        if not _has_col(conn, "messages", name):
            conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {ddl}")
    for name, ddl in _MISSING_GROUP_COLS:
        if not _has_col(conn, "groups", name):
            conn.execute(f"ALTER TABLE groups ADD COLUMN {name} {ddl}")

    # 会话类型：老库（没有 kind 列或值为空）一律按群聊处理
    conn.execute("UPDATE groups SET kind='group' WHERE kind IS NULL OR kind=''")

    # 升级到游标模式：老库没有 read_mid，以当前本地最新 mid 作为已读位置，
    # 避免把历史消息一次性全算成未读（升级后新到的消息才会亮气泡）。
    _backfill_read_mid(conn)

    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver < SCHEMA_VERSION:
        _backfill(conn)
        if ver < 4:
            # 首次升级到 FTS5：回填全部历史消息；之后由触发器增量维护
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _backfill_read_mid(conn):
    """给尚未初始化读游标的会话按当前本地最大 mid 播种（幂等）。"""
    rows = conn.execute(
        "SELECT g.group_id, "
        " (SELECT MAX(CAST(msg_key AS INTEGER)) FROM messages WHERE group_id=g.group_id) AS top "
        "FROM groups g WHERE g.read_mid IS NULL OR g.read_mid=''"
    ).fetchall()
    for r in rows:
        conn.execute(
            "UPDATE groups SET read_mid=?, unread=0 WHERE group_id=?",
            (str(r["top"] or 0), r["group_id"]))
    if rows:
        conn.commit()


# 系统提示判定：与前端 msgMeta.special 同源（recall / type 100,322,344 / 官方机器人）
# 左栏预览、未读数、群主未读数都走这一套，避免几处口径漂移。
NOT_SYS_SQL = ("COALESCE(recall,0)=0 AND COALESCE(type,0) NOT IN (100,322,344) "
               "AND COALESCE(sender_id,'') <> '5394206608' "
               "AND COALESCE(json_extract(extra,'$.sys_type'),0)=0")


def is_system_row(recall=None, type_=None, sender_id=None, extra=None):
    """一条消息是不是系统提示。touch_group_last / 同步快照 / 推送入库共用，
    与 NOT_SYS_SQL、前端 msgMeta.special 保持同一口径（含 extra.sys_type）。"""
    if recall or (type_ in (100, 322, 344)) or str(sender_id or '') == '5394206608':
        return True
    if extra:
        try:
            d = json.loads(extra) if isinstance(extra, (str, bytes)) else extra
        except Exception:
            return False
        if isinstance(d, dict) and d.get('sys_type'):
            return True
    return False


def _preview(text, limit=80):
    s = (text or "").strip()
    # 引用消息的预览只取回复正文：按虚线分隔切段，最后一段才是本人说的话
    # （二次引用的正文里还套着内层引用，所以取最后一段而不是正则第一段）
    parts = re.split(r"\n[-\u2014\u2013\s]{5,}\n", s)
    if len(parts) > 1:
        s = "[引用] " + parts[-1]
    s = s.replace("\u300c", "").replace("\u300d", "")
    return re.sub(r"\s+", " ", s).strip()[:limit]


def _backfill(conn):
    """把老数据（extra JSON / 消息里的 sender）回填到新列和新表。"""
    # 1) 消息类型从 extra 里解出来
    conn.execute("""
        UPDATE messages SET
          type       = COALESCE(type, json_extract(extra, '$.type')),
          media_type = COALESCE(media_type, json_extract(extra, '$.media_type')),
          sub_type   = COALESCE(sub_type, json_extract(extra, '$.sub_type'))
        WHERE extra IS NOT NULL
    """)
    conn.execute("""
        UPDATE messages SET recall = 1
        WHERE type = 344 OR sub_type = 101
    """)
    # 老数据的 fids 有些本来就躺在 extra JSON 里，先捞回独立列
    conn.execute("""
        UPDATE messages SET fids = json_extract(extra, '$.fids')
        WHERE (fids IS NULL OR fids = '')
          AND extra IS NOT NULL AND extra LIKE '%fids%'
    """)

    # 2) 用户表：从消息里的 uid + 当时的显示名兜底
    conn.execute("""
        INSERT OR IGNORE INTO users (uid, screen_name)
        SELECT sender_id, MIN(sender) FROM messages
        WHERE sender_id IS NOT NULL AND sender_id <> ''
          AND sender NOT LIKE 'uid:%'
        GROUP BY sender_id
    """)

    # 3) 群成员对（昵称等下次同步时批量补）
    conn.execute("""
        INSERT OR IGNORE INTO group_members (gid, uid)
        SELECT DISTINCT group_id, sender_id FROM messages
        WHERE sender_id IS NOT NULL AND sender_id <> ''
    """)

    # 4) 每个群的消息快照
    for row in conn.execute("SELECT group_id FROM groups").fetchall():
        gid = row["group_id"]
        last = conn.execute(
            "SELECT msg_key, sort_ts, content FROM messages WHERE group_id=? "
            "ORDER BY CAST(msg_key AS INTEGER) DESC LIMIT 1", (gid,)).fetchone()
        if last:
            conn.execute(
                "UPDATE groups SET last_mid=?, last_msg_at=?, last_preview=? WHERE group_id=?",
                (last["msg_key"], last["sort_ts"], _preview(last["content"]), gid))

    # 5) 同步游标
    conn.execute("""
        INSERT OR IGNORE INTO sync_state (gid, last_synced_mid, oldest_mid)
        SELECT group_id,
               CAST(MAX(CAST(msg_key AS INTEGER)) AS TEXT),
               CAST(MIN(CAST(msg_key AS INTEGER)) AS TEXT)
        FROM messages GROUP BY group_id
    """)
    conn.commit()


# ---------- 写入 ----------

def upsert_group(conn, group_id: str, name: str, member_count=None, synced_at=None,
                 commit=True, kind=None):
    conn.execute(
        """INSERT INTO groups (group_id, name, member_count, last_synced_at, kind)
           VALUES (?, ?, ?, ?, COALESCE(?, 'group'))
           ON CONFLICT(group_id) DO UPDATE SET
             name=COALESCE(NULLIF(excluded.name,''), groups.name),
             member_count=COALESCE(excluded.member_count, groups.member_count),
             last_synced_at=COALESCE(excluded.last_synced_at, groups.last_synced_at),
             kind=COALESCE(NULLIF(excluded.kind,''), groups.kind)""",
        (group_id, name or "", member_count, synced_at, kind),
    )
    if commit:
        conn.commit()


_GROUP_FIELDS = {"name", "member_count", "last_synced_at", "last_mid", "last_msg_at",
                 "last_preview", "unread", "begin_mid", "owner", "create_time", "kind"}


def update_group(conn, group_id: str, commit=True, **fields):
    """只更新白名单字段，None 表示不改。"""
    sets, vals = [], []
    for k, v in fields.items():
        if k in _GROUP_FIELDS and v is not None:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    vals.append(group_id)
    conn.execute(f"UPDATE groups SET {', '.join(sets)} WHERE group_id=?", vals)
    if commit:
        conn.commit()


def touch_group_last(conn, group_id, mid, ts, content, commit=True, system=None):
    """收到新消息时刷新会话快照（只在比现有最后一条更新时写）。

    系统提示（升级/进群/新微博/撤回等）只推进 last_mid / last_msg_at，
    不覆盖 last_preview —— 左栏预览要停在最近一条真实聊天消息上。
    system 由调用方显式传入；没传时按刚入库的那条消息查库兜底判定。
    """
    try:
        row = conn.execute("SELECT last_mid FROM groups WHERE group_id=?",
                           (group_id,)).fetchone()
    except sqlite3.Error:
        return False
    if row and row["last_mid"] and int(row["last_mid"] or 0) >= int(mid or 0):
        return False
    if system is None:
        try:
            mr = conn.execute(
                "SELECT recall, type, sender_id, extra FROM messages "
                "WHERE group_id=? AND msg_key=? LIMIT 1", (group_id, str(mid))).fetchone()
        except sqlite3.Error:
            mr = None
        system = bool(mr) and is_system_row(
            mr["recall"], mr["type"], mr["sender_id"], mr["extra"])
    if system:
        conn.execute(
            "UPDATE groups SET last_mid=?, last_msg_at=? WHERE group_id=?",
            (str(mid), ts, group_id))
    else:
        conn.execute(
            "UPDATE groups SET last_mid=?, last_msg_at=?, last_preview=? WHERE group_id=?",
            (str(mid), ts, _preview(content), group_id))
    if commit:
        conn.commit()
    return True


def upsert_message(conn, group_id: str, msg_key: str, sender: str, content: str,
                   time_str: str, sort_ts=None, sender_id=None, extra=None,
                   type=None, media_type=None, sub_type=None, recall=None, ref_mid=None,
                   fids=None, media_url=None, cover_fid=None):
    """写入一条消息；已存在则跳过（但会补写缺失的 fids / media_url / cover_fid）。返回是否为真正新增。"""
    if recall is None:
        recall = 1 if (type == 344 or sub_type == 101) else 0
    if fids and not isinstance(fids, str):
        fids = json.dumps(fids)
    cur = conn.execute(
        """INSERT INTO messages (group_id, msg_key, sender, sender_id, content,
                                 time_str, sort_ts, extra, type, media_type, sub_type,
                                 recall, ref_mid, fids, media_url, cover_fid)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(group_id, msg_key) DO NOTHING""",
        (group_id, msg_key, sender, sender_id, content, time_str, sort_ts, extra,
         type, media_type, sub_type, recall, ref_mid, fids, media_url, cover_fid),
    )
    inserted = cur.rowcount > 0
    if not inserted:
        # 原地撤回检测：同一 mid 服务端把消息本体改写成了 344 撤回提示
        # （微博撤回的第二种形态，不会另发独立提示、原文在服务端已消失）。
        # 库里保留原文不动，只登记标记 → revoked_mids 并入 → 前端「原文+删除线」。
        # 已是提示/系统类（344/322/100）的说明本来就撤过或非用户消息，跳过。
        if type == 344:
            c2 = conn.execute(
                "INSERT OR IGNORE INTO revoked_local (group_id, msg_key) "
                "SELECT ?, msg_key FROM messages WHERE group_id=? AND msg_key=? "
                "AND COALESCE(type, 0) NOT IN (100, 322, 344)",
                (group_id, group_id, msg_key))
            if c2.rowcount:
                _revoked_cache.pop(group_id, None)
    if not inserted and fids:
        # 老数据补 fid：只在还空着时写，避免覆盖
        conn.execute(
            "UPDATE messages SET fids=? WHERE group_id=? AND msg_key=? "
            "AND (fids IS NULL OR fids='')", (fids, group_id, msg_key))
    if not inserted and (media_url or cover_fid):
        # 老数据补表情直链 / 视频封面
        if media_url:
            conn.execute(
                "UPDATE messages SET media_url=? WHERE group_id=? AND msg_key=? "
                "AND (media_url IS NULL OR media_url='')", (media_url, group_id, msg_key))
        if cover_fid:
            conn.execute(
                "UPDATE messages SET cover_fid=? WHERE group_id=? AND msg_key=? "
                "AND (cover_fid IS NULL OR cover_fid='')", (str(cover_fid), group_id, msg_key))
    return inserted


def upsert_user(conn, uid, screen_name=None, remark=None, remark_py=None, commit=True):
    if not uid:
        return
    conn.execute(
        """INSERT INTO users (uid, screen_name, remark, remark_py, updated_at)
           VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
           ON CONFLICT(uid) DO UPDATE SET
             screen_name=COALESCE(NULLIF(excluded.screen_name,''), users.screen_name),
             remark=COALESCE(NULLIF(excluded.remark,''), users.remark),
             remark_py=COALESCE(NULLIF(excluded.remark_py,''), users.remark_py),
             updated_at=excluded.updated_at""",
        (str(uid), screen_name, remark, remark_py),
    )
    if commit:
        conn.commit()


def upsert_users(conn, items, commit=True):
    """items: [{'uid':..,'screen_name':..,'remark':..,'remark_py':..}, ...]"""
    rows = [(str(x["uid"]), x.get("screen_name"), x.get("remark"), x.get("remark_py"))
            for x in items if x.get("uid")]
    if not rows:
        return 0
    conn.executemany(
        """INSERT INTO users (uid, screen_name, remark, remark_py, updated_at)
           VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
           ON CONFLICT(uid) DO UPDATE SET
             screen_name=COALESCE(NULLIF(excluded.screen_name,''), users.screen_name),
             remark=COALESCE(NULLIF(excluded.remark,''), users.remark),
             remark_py=COALESCE(NULLIF(excluded.remark_py,''), users.remark_py),
             updated_at=excluded.updated_at""",
        rows,
    )
    if commit:
        conn.commit()
    return len(rows)


def upsert_members(conn, gid, items, commit=True):
    """items: [{'uid':..,'nick':..}, ...]"""
    rows = [(str(gid), str(x["uid"]), x.get("nick") or "")
            for x in items if x.get("uid")]
    if not rows:
        return 0
    conn.executemany(
        """INSERT INTO group_members (gid, uid, nick, updated_at)
           VALUES (?, ?, ?, datetime('now', 'localtime'))
           ON CONFLICT(gid, uid) DO UPDATE SET
             nick=COALESCE(NULLIF(excluded.nick,''), group_members.nick),
             updated_at=excluded.updated_at""",
        rows,
    )
    if commit:
        conn.commit()
    return len(rows)


_SYNC_FIELDS = {"last_synced_mid", "oldest_mid", "begin_mid", "last_read_mid"}


def touch_sync(conn, gid, commit=True, **fields):
    """写同步游标：插入或只更新给定字段（None 不改）。"""
    conn.execute("INSERT OR IGNORE INTO sync_state (gid) VALUES (?)", (str(gid),))
    sets, vals = [], []
    for k, v in fields.items():
        if k in _SYNC_FIELDS and v is not None:
            sets.append(f"{k}=?")
            vals.append(str(v))
    if sets:
        vals.append(str(gid))
        conn.execute(
            f"UPDATE sync_state SET {', '.join(sets)}, "
            f"updated_at=datetime('now','localtime') WHERE gid=?", vals)
    if commit:
        conn.commit()


def get_sync(conn, gid):
    row = conn.execute("SELECT * FROM sync_state WHERE gid=?", (str(gid),)).fetchone()
    return dict(row) if row else {}


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn, key, value, commit=True):
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    if commit:
        conn.commit()


# ---------- 查询 ----------

def list_groups(conn):
    return conn.execute(
        "SELECT g.*, (SELECT COUNT(*) FROM messages m WHERE m.group_id=g.group_id) AS msg_count "
        "FROM groups g ORDER BY COALESCE(g.last_msg_at, 0) DESC, g.name"
    ).fetchall()


def preview_map(conn):
    """左栏预览：每个群取最近一条「非系统提示」消息现算，不信任 groups.last_preview。

    last_preview 是快照片段，历史上有三条写入路径会把它写成系统提示或旧消息
    （实时推送、翻页回填、contacts 快照），单靠修正写入清不掉库里已有的脏值。
    这里从消息表现算，群数量是几十级别、每群一次索引查询，成本可忽略。
    没有本地消息的群保留快照预览，作为「还没同步下来」时的兜底。
    """
    out = {}
    for r in conn.execute("SELECT group_id, last_preview FROM groups").fetchall():
        gid = r["group_id"]
        m = conn.execute(
            "SELECT content FROM messages WHERE group_id=? AND " + NOT_SYS_SQL +
            " ORDER BY CAST(msg_key AS INTEGER) DESC LIMIT 1", (gid,)).fetchone()
        out[gid] = _preview(m["content"]) if m else (r["last_preview"] or "")
    return out


def _mid_int(v):
    """把 mid 字符串安全转成整数；空/非法值当 0。"""
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def seed_read_mid(conn, gid, top=None, commit=True):
    """新会话首次入库时给 read_mid 播种，只写一次，绝不后退。

    top 传入首次拉到的最新 mid（避免把首次同步的一整批历史算成未读）；
    不传则取本地当前最大 mid。
    """
    gid = str(gid)
    row = conn.execute(
        "SELECT read_mid FROM groups WHERE group_id=?", (gid,)).fetchone()
    if not row or row["read_mid"]:
        return
    if top is None:
        top = conn.execute(
            "SELECT MAX(CAST(msg_key AS INTEGER)) FROM messages WHERE group_id=?",
            (gid,)).fetchone()[0]
    conn.execute(
        "UPDATE groups SET read_mid=?, unread=0 WHERE group_id=? "
        "AND (read_mid IS NULL OR read_mid='')", (str(_mid_int(top)), gid))
    if commit:
        conn.commit()


def mark_read(conn, gid, commit=True):
    """把本地已读游标推进到该会话当前最大 mid（只进不退）。

    未读由 read_mid 推导，不再依赖 groups.unread 计数；这里同步把旧列清零，
    兼容任何仍读旧字段的代码。
    """
    gid = str(gid)
    top = conn.execute(
        "SELECT MAX(CAST(msg_key AS INTEGER)) FROM messages WHERE group_id=?",
        (gid,)).fetchone()[0]
    top = _mid_int(top)
    conn.execute(
        "UPDATE groups SET read_mid=?, unread=0 WHERE group_id=? "
        "AND (read_mid IS NULL OR read_mid='' OR CAST(read_mid AS INTEGER) < ?)",
        (str(top), gid, top))
    if commit:
        conn.commit()


def unread_counts(conn, self_uid=None):
    """各群未读数：本地已读游标之后、非系统提示、非自己发的消息条数。

    mid 是数值递增的（CAST(msg_key AS INTEGER)），因此不再需要 groups.unread
    计数器或「最近 u 条」窗口——contacts 的缓存未读数、系统提示、旧消息都
    不会影响结果；读取消息或收到推送后推进 read_mid 即完成已读。
    """
    me = str(self_uid or "")
    out = {}
    for r in conn.execute(
            "SELECT group_id, read_mid FROM groups").fetchall():
        gid, rm_raw = r["group_id"], r["read_mid"]
        if rm_raw is None or rm_raw == "":
            out[gid] = 0
            continue
        out[gid] = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE group_id=? "
            "AND CAST(msg_key AS INTEGER) > ? AND " + NOT_SYS_SQL +
            " AND COALESCE(sender_id,'') <> ?", (gid, _mid_int(rm_raw), me)).fetchone()[0]
    return out


def owner_unread_counts(conn, self_uid=None):
    """各群未读消息里群主真实发言的条数（红气泡）。

    与 unread_counts 共用 read_mid 游标和 NOT_SYS_SQL，因此入群通知等
    sender_id=群主但 type=322 的系统提示不会被误算；若群主就是自己，也不提醒。
    """
    me = str(self_uid or "")
    out = {}
    for r in conn.execute(
            "SELECT group_id, owner, read_mid FROM groups").fetchall():
        gid, owner, rm_raw = r["group_id"], r["owner"], r["read_mid"]
        owner = str(owner or "")
        if not owner or rm_raw is None or rm_raw == "" or (me and owner == me):
            out[gid] = 0
            continue
        out[gid] = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE group_id=? "
            "AND CAST(msg_key AS INTEGER) > ? "
            "AND sender_id=? AND " + NOT_SYS_SQL,
            (gid, _mid_int(rm_raw), owner)).fetchone()[0]
    return out


def query_messages(conn, group_id, keyword=None, sender=None,
                   date_from=None, date_to=None, limit=500, offset=0,
                   include_recall=True, sender_id=None, order_desc=False,
                   before_mid=None, after_mid=None):
    """sender 兼容旧的「名字」筛选，sender_id 是新界面用的 uid 筛选。

    order_desc=True 时从最新往回取（界面默认：打开群先看到最新）。
    before_mid：只取 msg_key 比它更早的消息（向上翻页游标，同网页版 max_mid）。
    after_mid：只取 msg_key 比它更晚的消息（前后文视图向下翻页游标）。
    """
    sql = f"SELECT m.*, {display_name_sql(conn)} AS display_name {MSG_FROM} WHERE m.group_id = ?"
    params = [group_id]
    if keyword:
        sql += " AND m.content LIKE ?"
        params.append(f"%{keyword}%")
    if sender_id:
        sql += " AND m.sender_id = ?"
        params.append(str(sender_id))
    elif sender:
        sql += " AND (m.sender = ? OR m.sender_id = ?)"
        params += [sender, sender]
    if date_from:
        sql += " AND m.time_str >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND m.time_str <= ?"
        params.append(date_to + "~")
    if not include_recall:
        sql += " AND COALESCE(m.recall, 0) = 0"
    # mid 是雪花 id，单调递增，比 sort_ts 更可靠
    if before_mid:
        sql += " AND CAST(m.msg_key AS INTEGER) < ?"
        params.append(int(before_mid))
    if after_mid:
        sql += " AND CAST(m.msg_key AS INTEGER) > ?"
        params.append(int(after_mid))
    sql += " ORDER BY CAST(m.msg_key AS INTEGER) " + ("DESC" if order_desc else "ASC")
    sql += " LIMIT ? OFFSET ?"
    params += [limit, offset]
    return conn.execute(sql, params).fetchall()


def count_messages(conn, group_id, keyword=None, after_mid=None, before_mid=None,
                   include_recall=True):
    """数消息条数。

    after_mid：只数比它更晚的（定位视图里「还有多少条没看到」只有服务端数得准，
    前端只载入了锚点附近那一段，游标到真正最新之间是空的）。
    """
    sql = "SELECT COUNT(*) FROM messages m WHERE m.group_id=?"
    params = [group_id]
    if keyword:
        sql += " AND m.content LIKE ?"
        params.append(f"%{keyword}%")
    if not include_recall:
        sql += " AND COALESCE(m.recall, 0) = 0"
    if before_mid:
        sql += " AND CAST(m.msg_key AS INTEGER) < ?"
        params.append(int(before_mid))
    if after_mid:
        sql += " AND CAST(m.msg_key AS INTEGER) > ?"
        params.append(int(after_mid))
    return conn.execute(sql, params).fetchone()[0]


# ---------- 引用还原 ----------
# 微博客户端渲染引用时会把「被引用文本」还原成原消息的完整内容：引用一条本身
# 带引用的消息时显示多层（网页版实测），但接口 content 里往往只有正文一层。
# 这里做同样的还原：被引用文本 ≈ 某条更早消息的正文 → 合成完整引用文本给前端。

_QSEP_LINE = re.compile(r"[-\u2014\u2013\s]{5,}")
_QSYN_SEP = "- - - - - - - - - - - - - - -"
_quote_idx_cache = {}   # gid -> (消息总数, {正文键: [(mid, 显示名, content), ...]})


def _split_quote(text):
    """按括号深度配对拆出 (被引用文本, 正文)；不是引用格式返回 None。"""
    if not text or text[0] != "\u300c":
        return None
    depth, end = 0, -1
    for i, ch in enumerate(text):
        if ch == "\u300c":
            depth += 1
        elif ch == "\u300d":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return None
    rest = text[end + 1:]
    if rest.startswith("\n"):
        rest = rest[1:]
    lines = rest.split("\n")
    if not lines or not _QSEP_LINE.fullmatch(lines[0] or ""):
        return None
    return text[1:end], "\n".join(lines[1:])


def _qkey(text, strip_mention=False):
    """引用匹配键：去掉首部 @提及（仅冒号格式）并压缩全部空白后比较。
    空格格式的 @昵称 不剥——那常是原文里的真实提及（如「@某人 不行…」）。"""
    s = (text or "").strip()
    if strip_mention:
        s = re.sub(r"^@[^\s:：]{1,30}[:：]\s*", "", s)
    return re.sub(r"\s+", "", s)


def _quote_index(conn, gid):
    """群内「消息正文 → 消息」索引，按消息数变化失效。"""
    total = conn.execute("SELECT COUNT(*) FROM messages WHERE group_id=?",
                         (gid,)).fetchone()[0]
    cached = _quote_idx_cache.get(gid)
    if cached and cached[0] == total:
        return cached[1]
    idx = {}
    sql = (f"SELECT m.msg_key, m.content, {display_name_sql(conn)} AS dn {MSG_FROM} "
           "WHERE m.group_id=? ORDER BY CAST(m.msg_key AS INTEGER)")
    for mid, content, dn in conn.execute(sql, (gid,)):
        sp = _split_quote(content or "")
        body = sp[1] if sp else (content or "")
        key = _qkey(body)
        if key:
            idx.setdefault(key, []).append((int(mid), dn, content or ""))
    _quote_idx_cache[gid] = (total, idx)
    return idx


def enrich_quotes(conn, group_id, msgs):
    """【已停用】按正文反查原消息、合成完整引用层级。

    2026-11-24 起不再调用：网页端与移动端发出的引用文本格式本就不同（网页端
    每层补 @昵称:，移动端最外层没有），反查会让「移动端只带一层的引用」凭空
    多出层级，反而和网页版/移动端本身显示得不一致。现在统一由前端按文本渲染：
    有 @昵称: 就显示该层作者，没有就只显示引用内容，靠 ↑ 箭头跳原文。

    保留实现以便需要时可以恢复（恢复时要同时放回 serve.py 的调用）。
    """
    for m in msgs:
        content = m.get("content") or ""
        sp = _split_quote(content)
        if not sp:
            continue
        quoted, body = sp
        if quoted.startswith("\u300c") or not body.strip():
            continue                    # 数据里已带嵌套 / 没有正文可展示
        key = _qkey(quoted)
        if len(key) < 6:                # 太短容易误匹配
            continue
        idx = _quote_index(conn, group_id)
        mid_self = int(m.get("msg_key") or 0)
        cand = None
        for k in (key, _qkey(quoted, strip_mention=True)):
            lst = idx.get(k) if k else None
            if lst:
                earlier = [c for c in lst if c[0] < mid_self]
                if earlier:
                    cand = earlier[-1]  # 取最近的一条
                break
        if not cand:
            continue
        _ref_mid, ref_name, ref_content = cand
        m["quote_full"] = f"\u300c{ref_content}\u300d\n{_QSYN_SEP}\n{body}"
        m["quote_author"] = ref_name
    return msgs


# ---------- 引用跳转：按文本匹配定位原消息 ----------
# 接口层面没有结构化引用指针（2026-11-24 实测消息只有 13~14 个字段，无 ref），
# 引用跳转只能靠文本：把「被引用文本」归一化后，在全群消息里找归一化相等的
# 原消息。索引是纯内存哈希表，按群消息数失效，只有点箭头时才查询。

_jump_idx_cache = {}    # gid -> (消息总数, 长键索引, 键列表, 短正文索引, 全部 mid)

# 短文本（2~3 字）兜底的搜索窗口：锚点之前 30 分钟、且不超过 500 条消息，
# 两者同时满足才认（先到的边界就截断），避免「哈哈」「收到」这类短句乱指。
SHORT_WINDOW_SECS = 30 * 60
SHORT_WINDOW_MSGS = 500


def _jump_norm(s):
    """与前端 normText 同源的归一化：剥 @提及（带不带冒号都剥）、
    去引用括号/虚线/全部空白。表情码 [xx] 两边原样保留（有助于区分）。"""
    s = re.sub(r"@[^：:\n\s]{1,30}[:：]?", "", s or "")
    s = re.sub(r"[\u300c\u300d\u2014\u2013\-\s]+", "", s)
    return s


def _jump_index(conn, gid):
    total = conn.execute("SELECT COUNT(*) FROM messages WHERE group_id=?",
                         (gid,)).fetchone()[0]
    cached = _jump_idx_cache.get(gid)
    if cached and cached[0] == total:
        return cached[1], cached[2], cached[3], cached[4]
    idx, short_idx, keys, mids = {}, {}, [], []
    last_key = None
    sql = ("SELECT msg_key, content, sort_ts FROM messages WHERE group_id=? "
           "ORDER BY CAST(msg_key AS INTEGER)")
    for mid, content, ts in conn.execute(sql, (gid,)):
        content = content or ""
        mid = int(mid)
        seq = len(mids)
        mids.append(mid)
        sp = _split_quote(content)
        texts = [content]
        if sp:
            texts.append(sp[1])          # 引用消息的正文单独再索引一次
        seen = set()
        for t in texts:
            k = _jump_norm(t)
            if len(k) >= 4 and k not in seen:
                seen.add(k)
                lst = idx.setdefault(k, [])
                if not lst or lst[-1] != mid:
                    lst.append(mid)
                if k != last_key:
                    keys.append(k)
                    last_key = k
        # 2~3 字只索引「正文」，不索引整段引用：短文本匹配时正文才是一句话本身，
        # 整段会混进内层引用，噪音太大。存 (mid, sort_ts, 序号) 供窗口过滤。
        if sp:
            body_key = _jump_norm(sp[1])
        else:
            body_key = _jump_norm(content)
        if 2 <= len(body_key) <= 3:
            short_idx.setdefault(body_key, []).append((mid, float(ts or 0), seq))
    # keys 列表只用于前缀兜底扫描，取 (键) 即可
    _jump_idx_cache[gid] = (total, idx, keys, short_idx, mids)
    return idx, keys, short_idx, mids


def quote_target(conn, group_id, text, anchor_mid=None, body=None):
    """返回与 text 归一化匹配、且时间早于锚点的最近一条消息 msg_key，无命中 None。

    匹配顺序：①外层正文键（body，被引用消息自己的发言，唯一性最强）→
    ②整段全键精确 → 长前缀（被引用文本可能被截断）→ 原文更短
    （网页端引用会把还原后的整段塞进来，比移动端存的正文长）→
    ④短文本兜底：2~3 字只在锚点前 30 分钟 / 500 条内找最近一条正文命中。
    同键多条命中时取锚点之前最近的一条；锚点之前没有命中就视为该档未命中，
    继续降档重试——引用必定指向更早的消息，绝不返回锚点之后的候选。
    """
    idx, keys, short_idx, mids = _jump_index(conn, group_id)
    anchor = int(anchor_mid) if anchor_mid else 0
    nb = ""

    def pick(mid_list):
        if not anchor:
            return mid_list[0]      # 无锚点（理论上不会发生）：退化为最早一条
        earlier = [m for m in mid_list if m < anchor]
        return earlier[-1] if earlier else None

    # 0) 外层正文键优先：正文只属于目标消息，不受嵌套引用污染。
    #    正文太弱（去掉表情码后为空，或归一化 <4 字，如「哈哈」「[捂嘴哭]」）
    #    时跳过本遍，退回整段流程。
    if body:
        nb = _jump_norm(body)
        if len(nb) >= 4 and re.sub(r"\[[^\[\]]{1,12}\]", "", body).strip():
            for cut in (len(nb), 60, 30, 12):
                if cut <= 3:
                    break
                lst = idx.get(nb[:cut])
                if lst:
                    hit = pick(lst)
                    if hit is not None:
                        return str(hit)

    nq = _jump_norm(text)
    # 2~3 字不走下面的长键路径（cut<=3 会直接 break），交给末尾的短文本兜底

    # 1) 精确（含逐步截短重试：长引用被截断的场景）
    for cut in (len(nq), 60, 30, 12):
        if cut <= 3:
            break
        lst = idx.get(nq[:cut])
        if lst:
            hit = pick(lst)
            if hit is not None:
                return str(hit)
    # 2) 前缀兜底：两边键互为前缀（≥10 字，避免误匹配），整段与正文键各试一次
    for p in ((nq,) if len(nq) >= 10 else ()) + \
             ((nb,) if len(nb) >= 10 else ()):
        probe = p[:20]
        cands = []
        for k in keys:
            if len(k) >= 8 and (k.startswith(probe) or probe.startswith(k[:20])):
                cands.extend(idx[k])
        if cands:
            cands.sort()
            hit = pick(cands)
            if hit is not None:
                return str(hit)
    # 3) 子串兜底（最后手段）：引用侧可能掐掉原文开头，前缀匹配不成立时，
    #    退化到「正文键是某条更早消息键的子串」。≥10 字才启用；键数即消息数，
    #    一次全扫仅几毫秒，且只在前面全部未命中时才会走到。
    if len(nb) >= 10:
        cands = []
        for k, lst in idx.items():
            if len(k) >= 8 and nb in k:
                cands.extend(lst)
        if cands:
            cands.sort()
            hit = pick(cands)
            if hit is not None:
                return str(hit)

    # 4) 短文本兜底：2~3 字的引用（如「王姐」）不进长键索引，这里在锚点之前
    #    30 分钟且 500 条以内找正文归一化完全相同的最近一条；两个边界先到哪个
    #    就按哪个截断。锚点本身不在库里（极端情况）就宁可不认。
    if 2 <= len(nq) <= 3 and anchor:
        row = conn.execute(
            "SELECT sort_ts FROM messages WHERE group_id=? AND msg_key=?",
            (group_id, str(anchor))).fetchone()
        if row and row[0] is not None:
            ats = float(row[0])
            before = bisect.bisect_left(mids, anchor)
            cands = [m for m, ts, seq in short_idx.get(nq, [])
                     if m < anchor
                     and 0 <= ats - float(ts or 0) <= SHORT_WINDOW_SECS
                     and before - seq <= SHORT_WINDOW_MSGS]
            if cands:
                return str(max(cands))
    return None


def quote_author_names(conn, group_id, items):
    """批量反查无名引用层的作者显示名（移动端引用不带 @昵称: 前缀）。

    items: [{"mid": 锚点消息msg_key, "t": 被引用文本, "b": 被引用消息自己的正文}, ...]
    逐条走 quote_target（内存索引，毫秒级）定位原消息 → 取其发送者的
    显示名（群昵称 > 备注 > 微博昵称）。查不到/太短的占位引用返回 None，
    前端保持原样「引用」占位。与输入列表等长的 list[str|None]。
    """
    out = []
    for it in items:
        try:
            hit = quote_target(conn, group_id, str(it.get("t") or ""),
                               anchor_mid=it.get("mid"), body=it.get("b"))
        except Exception:
            hit = None
        name = None
        if hit:
            row = conn.execute(
                "SELECT " + display_name_sql(conn) + " AS dn " + MSG_FROM +
                " WHERE m.group_id=? AND m.msg_key=?",
                (group_id, str(hit))).fetchone()
            dn = row["dn"] if row else None
            if dn and dn != "未知成员":
                name = dn
        out.append(name)
    return out


def messages_around(conn, group_id, mid, limit=40):
    """取 mid 前后各一半的消息（含 mid 本身），按时间正序返回。"""
    try:
        anchor = int(mid)
    except (TypeError, ValueError):
        return []
    half = max(limit // 2, 5)
    before = query_messages(conn, group_id, limit=half + 1, order_desc=True,
                            before_mid=anchor + 1)
    after = conn.execute(
        "SELECT m.*, " + display_name_sql(conn) + " AS display_name " + MSG_FROM +
        " WHERE m.group_id=? AND CAST(m.msg_key AS INTEGER) > ? "
        "ORDER BY CAST(m.msg_key AS INTEGER) LIMIT ?",
        (group_id, anchor, half)).fetchall()
    rows = list(reversed(before)) + list(after)
    return rows


# ---------- 撤回关联 ----------
# 只有能「精确确定被撤 mid」的撤回才划原文删除线，登记在 revoked_local：
#   · 实时 331 帧 info.ids 直接给出被撤原文 mid（mark_revoked_by_mids）；
#   · 原地撤回：同 mid 原文被服务端改写成 344（save_page 里的检测）。
# 微博还有一类独立提示行形态（type=344「xxx 撤回了一条消息」，原文保留且
# recall=0），但提示行不带被撤 mid，只能靠「同发送者紧邻下一条」猜，会误伤
# 提示前碰巧发出的正常消息（移动端并无删除线）。故不再用启发式推断。

_revoked_cache = {}          # gid -> (消息总数, {msg_key, ...})


def mark_revoked_by_mids(conn, group_id, msg_keys):
    """按 mid 显式登记撤回（实时 331 帧用）。

    只登记本地确实存在、且本体不是提示/系统类的消息；返回本次真正新增的
    mid 列表，调用方据此广播 recall，前端按 mid 精确划删除线。
    """
    newly = []
    for raw in msg_keys:
        mid = str(raw).strip()
        if not mid:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO revoked_local (group_id, msg_key) "
            "SELECT ?, ? FROM messages WHERE group_id=? AND msg_key=? "
            "AND COALESCE(type, 0) NOT IN (100, 322, 344)",
            (group_id, mid, group_id, mid))
        if cur.rowcount:
            newly.append(mid)
    if newly:
        _revoked_cache.pop(group_id, None)
    return newly


def revoked_mids(conn, group_id):
    """返回该群已精确确认撤回的消息 msg_key 集合（缓存）。

    仅来自 revoked_local：实时 331 帧登记 + 原 mid 被改写成 344 的原地撤回。
    不再用「紧邻 344 提示」的启发式推断——那会误伤提示前的正常消息。
    """
    total = conn.execute("SELECT COUNT(*) FROM messages WHERE group_id=?",
                         (group_id,)).fetchone()[0]
    cached = _revoked_cache.get(group_id)
    if cached and cached[0] == total:
        return cached[1]
    rev = set()
    for (mid,) in conn.execute(
            "SELECT msg_key FROM revoked_local WHERE group_id=?", (group_id,)):
        rev.add(str(mid))
    _revoked_cache[group_id] = (total, rev)
    return rev


def list_senders(conn, group_id):
    """按人筛选 / @ 补全共用：uid + 显示名 + 微博昵称/备注/拼音 + 发言数，按发言数倒序。

    @ 提及按网页版规则插入微博昵称 screen_name，所以额外带出原始昵称与备注，
    避免显示名是群昵称/备注时 @ 到错的名字。
    """
    return conn.execute(
        f"SELECT m.sender_id AS uid, {display_name_sql(conn)} AS name, "
        "MAX(u.screen_name) AS screen_name, MAX(u.remark) AS remark, "
        "MAX(u.remark_py) AS remark_py, COUNT(*) AS cnt "
        f"{MSG_FROM} WHERE m.group_id = ? AND m.sender_id IS NOT NULL AND m.sender_id <> '' "
        f"GROUP BY m.sender_id ORDER BY cnt DESC",
        (group_id,),
    ).fetchall()


def get_message(conn, group_id, msg_key):
    """按 mid 取单条，供「跳转到引用」用。"""
    return conn.execute(
        f"SELECT m.*, {display_name_sql(conn)} AS display_name {MSG_FROM} "
        f"WHERE m.group_id=? AND m.msg_key=?", (group_id, str(msg_key))).fetchone()


def group_snapshot(conn, group_id):
    return conn.execute("SELECT * FROM groups WHERE group_id=?", (group_id,)).fetchone()


# ---------- 图片媒体（fid 为键，本地缓存） ----------

def upsert_media(conn, fid, gid=None, ext=None, size=None, ratio=None, path=None,
                 commit=True):
    conn.execute(
        """INSERT INTO media (fid, gid, ext, bytes, ratio, path, created_at)
           VALUES (?, ?, ?, ?, ?, ?, datetime('now','localtime'))
           ON CONFLICT(fid) DO UPDATE SET
             gid=COALESCE(media.gid, excluded.gid),
             ext=COALESCE(media.ext, excluded.ext),
             bytes=COALESCE(media.bytes, excluded.bytes),
             ratio=COALESCE(media.ratio, excluded.ratio),
             path=COALESCE(media.path, excluded.path)""",
        (str(fid), gid, ext, size, ratio, path))
    if commit:
        conn.commit()


def get_media(conn, fid):
    return conn.execute("SELECT * FROM media WHERE fid=?", (str(fid),)).fetchone()


def count_missing_fids(conn, group_id=None):
    sql = ("SELECT COUNT(*) FROM messages WHERE media_type=1 "
           "AND (fids IS NULL OR fids='')")
    params = []
    if group_id:
        sql += " AND group_id=?"
        params.append(group_id)
    return conn.execute(sql, params).fetchone()[0]


def list_missing_fids(conn, group_id=None, limit=200):
    sql = ("SELECT group_id, msg_key FROM messages WHERE media_type=1 "
           "AND (fids IS NULL OR fids='')")
    params = []
    if group_id:
        sql += " AND group_id=?"
        params.append(group_id)
    sql += " ORDER BY CAST(msg_key AS INTEGER) DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def daily_message_counts(conn, group_id=None, date_from=None, date_to=None):
    """按天统计非系统消息条数，供日期选择日历做热度着色。

    与未读计数、AI 检索共用 NOT_SYS_SQL，排除撤回/入群/新微博/官方机器人等系统提示。
    time_str 形如 'YYYY-MM-DD HH:MM'，取前 10 位作为日期键；日期范围用字符串比较，
    与 query_messages 的 date_from / date_to 口径完全一致。
    """
    sql = ("SELECT substr(m.time_str, 1, 10) AS day, COUNT(*) AS cnt "
           "FROM messages m WHERE " + NOT_SYS_SQL)
    params = []
    if group_id:
        sql += " AND m.group_id = ?"
        params.append(group_id)
    if date_from:
        sql += " AND m.time_str >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND m.time_str <= ?"
        params.append(date_to + "~")
    sql += " GROUP BY day"
    return {r["day"]: r["cnt"] for r in conn.execute(sql, params).fetchall()}
