"""微博群聊同步器。

两种后端：
  默认  直连接口（weibo_api.WeiboClient）—— 不启动任何浏览器，只读加密凭证 cookies.dat
  --browser  浏览器自动化（Playwright + Chromium）—— 仅在 cookie 失效、需重新登录时用

原理：调用 /webim/groupchat/query_messages.json，用 max_mid 翻页拉全部历史，
去重后写入本地 SQLite。

用法：
    py sync.py list                    列出所有群聊
    py sync.py sync                    同步所有群聊（增量）
    py sync.py sync 券商交流群          只同步指定群（可多个，空格分隔）
    py sync.py backfill 群名 --until 2026-01-01   往前补历史
    py sync.py sync --browser          降级到浏览器模式
"""

import asyncio
import json
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from store import (NOT_SYS_SQL, _preview, get_conn, get_sync,  # noqa: E402
                   is_system_row, seed_read_mid, touch_group_last, touch_sync,
                   update_group, upsert_group, upsert_members, upsert_message,
                   upsert_user, upsert_users)

USER_DATA = ROOT / "user_data"
CHAT_URL = "https://api.weibo.com/chat"
PAGE_SIZE = 50          # 每页拉取条数（接口实测 count=50 返回 50 条；原 20 为对齐网页版翻页节奏）
PAGE_DELAY = 1.0        # 每页基准间隔：模拟人快速浏览网页版的节奏（约 1s 翻一页）
PAGE_DELAY_RANGE = (0.8, 1.6)   # 每页实际间隔在此区间随机抖动，避免机械节奏
MAX_PAGES_PER_GROUP = 40   # 单次运行单群页数上限（40×50=2000 条，与原 100×20 等量，保险丝）
RECENT_DAYS = 7         # 第一阶段：只拉最近 7 天，让界面尽快可用
TARGET_DAYS = 180       # 第二阶段：补齐最近 180 天

# 长任务守护：浏览器长跑可能被系统杀掉，脚本会自动重启并从断点续传
_TASK_DONE = False
_BACKFILL_UNTIL = None
SOURCE = 209678993      # 网页版固定 source 参数


async def fetch_json(backend, path_and_query):
    """统一取数出口。

    backend 是 WeiboClient 时直接走 HTTPS 接口；是 Playwright Page 时在页面上下文里 fetch。
    """
    if hasattr(backend, "evaluate"):
        return await backend.evaluate(
            """async (url) => {
                const r = await fetch(url, {credentials: 'include'});
                if (!r.ok) return {__status: r.status};
                return await r.json();
            }""",
            path_and_query,
        )
    return await asyncio.to_thread(backend.get, path_and_query)


async def list_conversations(backend):
    """拉取会话列表里的**全部**会话：群聊 + 单聊（含官方账号推送）。

    会话条目自带「最后一条消息 + 未读数」，一起取回来，界面列表就不用再查了。

    类型判定：群 id 是 16 位左右的大整数，单聊对象是 10 位 uid；
    id 为负数的是「留言板」这类虚拟聚合会话（未关注人私信），不在这里展开。
    """
    data = await fetch_json(
        backend,
        f"/webim/2/direct_messages/contacts.json?special_source=3&add_virtual_user=3,4"
        f"&is_show_admin=1&source={SOURCE}&t={int(time.time() * 1000)}",
    )
    contacts = data.get("contacts") or []
    out = []
    for c in contacts:
        u = c.get("user") or {}
        uid = str(u.get("id") or "")
        if not uid or uid.startswith("-"):
            continue
        kind = "group" if len(uid) >= 14 else "user"
        m = c.get("message") or {}
        text = m.get("text")
        out.append({
            "gid": uid,
            "kind": kind,
            "name": u.get("name") or u.get("screen_name") or "",
            "member_count": u.get("member_count"),
            "verified": bool(u.get("verified")),
            "last_mid": str(m.get("id") or m.get("mid") or "") or None,
            "last_msg_at": parse_created_at(m.get("created_at")),
            "last_preview": (text or "")[:80] if isinstance(text, str) else "",
            "unread": int(c.get("unread_count") or 0),
        })
    return out


async def list_groups(backend):
    """只保留群聊（CLI 的 list/backfill 仍按群组织）。"""
    return [g for g in await list_conversations(backend) if g.get("kind") == "group"]


def parse_created_at(s):
    """网页版会话预览里的时间格式：'Mon Nov 23 17:36:00 +0800 2026' → unix 秒。"""
    if not s:
        return None
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%a %b %d %H:%M:%S %Y"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except Exception:
            continue
    return None


def apply_contacts(conn, groups):
    """把会话列表里的名称/时间/预览快照写进库（未读不用服务端值）。

    member_count 不在这里写：contacts 里常是 0（无数据），真实成员数由
    query_group（sync_meta）维护，避免互相覆盖。
    last_preview 同理：contacts 里的预览是微博原文（二次引用会带整段
    「」和虚线），还常是系统提示或几小时前的旧消息。本地已有消息的群
    一律用库里最近一条非系统提示消息重算，contacts 只给还没有本地消息的群兜底。

    快照只许往前走：contacts 是服务端会话列表的缓存，可能比本地已入库的
    消息还旧（列表缓存滞后、或本地刚被实时推送补了几条）。以前这里无条件
    覆盖 last_mid / last_msg_at，左栏就会显示成几小时前的那条预览和时间，
    而点开群却能看见更新的正文——两边对不上。现在只有不比本地旧才写。
    """
    for g in groups:
        upsert_group(conn, g["gid"], g.get("name") or "", None, commit=False,
                     kind=g.get("kind") or "group")
        # 预览与快照时间分开处理：先按库里最近一条非系统提示消息重算，
        # 不受下面「快照不许倒退」的 continue 影响；没有本地消息时保留 contacts 兜底
        prev = conn.execute(
            "SELECT content FROM messages WHERE group_id=? AND " + NOT_SYS_SQL +
            " ORDER BY CAST(msg_key AS INTEGER) DESC LIMIT 1", (g["gid"],)).fetchone()
        preview = _preview(prev["content"]) if prev else None
        # 未读改由本地 read_mid 游标推导，contacts.unread_count 不再写入：
        # 它是服务端缓存值，含系统提示且常滞后，写回会让已读气泡反复复活。
        c_mid, c_ts = g.get("last_mid"), g.get("last_msg_at")
        if not c_mid and not c_ts:
            continue
        row = conn.execute("SELECT last_mid, last_msg_at FROM groups WHERE group_id=?",
                           (g["gid"],)).fetchone()
        try:
            local_ts = float((row["last_msg_at"] if row else 0) or 0)
        except (TypeError, ValueError):
            local_ts = 0.0
        try:
            local_mid = int((row["last_mid"] if row else 0) or 0)
        except (TypeError, ValueError):
            local_mid = 0
        if c_ts:
            if float(c_ts) < local_ts:
                continue
        elif c_mid and int(c_mid) < local_mid:
            continue
        conn.execute(
            "UPDATE groups SET last_mid=?, last_msg_at=?, "
            "last_preview=COALESCE(?, last_preview) WHERE group_id=?",
            (c_mid, c_ts, preview, g["gid"]))
    conn.commit()


def ts_to_str(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def parse_message(gid, m):
    """接口消息对象 → 入库用的扁平结构（字段与网页版对齐）。"""
    mid = m.get("id")
    if not mid:
        return None
    uid = str(m.get("from_uid") or "")
    fu = m.get("from_user") or {}
    screen = (fu.get("screen_name") or "").strip()
    content = m.get("content")
    if content is None:
        content = ""
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)

    type_ = m.get("type")
    media_type = m.get("media_type")
    sub_type = m.get("sub_type")
    recall = 1 if (type_ == 344 or sub_type == 101) else 0

    # 引用/回复信息目前放在 data 里；先原样留着，供以后做「跳到引用处」
    data = m.get("data") or {}
    ref_mid = None
    if isinstance(data, dict):
        cand = data.get("mid") or data.get("ref_mid") or data.get("id")
        try:
            if cand and int(cand) != int(mid):
                ref_mid = str(cand)
        except Exception:
            pass
    extra_obj = {"type": type_, "media_type": media_type, "sub_type": sub_type}
    if data:
        extra_obj["data"] = data
    if m.get("fids"):
        extra_obj["fids"] = m.get("fids")

    # 链接卡片：群接口在 url_objects[].info 里带长链/标题/描述，但 title/desc
    # 实测多为空。这里只精简存 url_short/url_long/page_id（不整坨存，避免
    # interaction_tip 那一堆计数器撑大数据库），供后端 /api/link_preview 使用。
    for uo in (m.get("url_objects") or []):
        if not isinstance(uo, dict):
            continue
        info = uo.get("info") or {}
        short_url = (info.get("url_short") or uo.get("url") or "").strip()
        long_url = (info.get("url_long") or "").strip()
        if short_url or long_url:
            extra_obj["link"] = {
                "short": short_url,
                "long": long_url,
                "title": (info.get("title") or "").strip(),
                "desc": (info.get("description") or "").strip(),
            }
            break

    # 动画表情（media_type 15）：没有 mss fid，图在 pic_infos 里，直接记直链
    media_url = None
    if media_type == 15:
        for pi in (m.get("pic_infos") or []):
            u = pi.get("bmiddle_pic") or pi.get("original_pic") or pi.get("thumbnail_pic")
            if u:
                media_url = u.replace("http://", "https://")
                break
        if not media_url and m.get("pids"):
            media_url = ("https://wx2.sinaimg.cn/bmiddle/%s.jpg" % m["pids"][0])

    # 视频（media_type 10）：fids[0] 是视频文件，封面 fid 在 annotations 里
    cover_fid = None
    if media_type == 10:
        cf = (m.get("annotations") or {}).get("video_pic_fid")
        if cf:
            cover_fid = str(cf)

    return {
        "mid": str(mid),
        "uid": uid,
        "screen_name": screen,
        "sender": screen or (f"uid:{uid}" if uid else ""),
        "content": content,
        "time_str": ts_to_str(m.get("time")),
        "ts": int(m.get("time") or 0),
        "type": type_,
        "media_type": media_type,
        "sub_type": sub_type,
        "recall": recall,
        "ref_mid": ref_mid,
        "fids": m.get("fids") or None,
        "media_url": media_url,
        "cover_fid": cover_fid,
        "extra": json.dumps(extra_obj, ensure_ascii=False),
    }


def parse_dm_message(conv_id, m):
    """单聊接口消息对象 → 入库用的扁平结构。

    单聊（/webim/2/direct_messages/conversation.json）和群聊的字段完全不同：
    text / created_at（'Thu Nov 26 08:28:53 +0800 2026'）/ sender_id / media_type。
    统一映射成 messages 表那套（type=1 普通消息，media_type 保留原值）。
    """
    mid = m.get("idstr") or m.get("id")
    if not mid:
        return None
    uid = str(m.get("sender_id") or "")
    screen = (m.get("sender_screen_name") or "").strip()
    content = m.get("text")
    if content is None:
        content = ""
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)

    media_type = m.get("media_type")
    ts = parse_created_at(m.get("created_at")) or 0

    # 链接卡片（media_type 13/14/17 等）：正文只有一条 t.cn 短链，
    # 卡片的标题在 url_objects 里，补在链接前面，列表里才看得懂是什么内容
    title = ""
    for uo in (m.get("url_objects") or []):
        info = uo.get("info") or {}
        title = (info.get("title") or info.get("description") or "").strip()
        if not title:
            title = ((uo.get("object") or {}).get("display_name") or "").strip()
        if title:
            break
    if title and title not in content:
        content = f"{title}\n{content}".strip()

    # 附件：单聊图片没有 mss fid，只有 att_ids——实测 att_ids[0] 直接当 fid 用
    # （/2/mss/msget_thumbnail?fid=<att_id> 能拿到原图），所以照样塞进 fids 列，
    # 前端就能和群聊图片一样正常显示。
    att_ids = [str(x) for x in (m.get("att_ids") or []) if x]
    extra_obj = {"dm": 1, "dm_type": m.get("dm_type"), "media_type": media_type,
                 "sys_type": m.get("sys_type"), "recall_status": m.get("recall_status")}

    return {
        "mid": str(mid),
        "uid": uid,
        "screen_name": screen,
        "sender": screen or (f"uid:{uid}" if uid else ""),
        "content": content,
        "time_str": ts_to_str(ts),
        "ts": ts,
        "type": 1,
        "media_type": media_type,
        "sub_type": m.get("sub_type"),
        "recall": 0,
        "ref_mid": None,
        "fids": json.dumps(att_ids, ensure_ascii=False) if att_ids else None,
        "media_url": None,
        "cover_fid": None,
        "extra": json.dumps(extra_obj, ensure_ascii=False),
    }


def save_dm_page(conn, conv_id, msgs):
    """写一页单聊消息（没有成员表概念，只更新用户昵称与会话快照）。

    返回 (新增条数, 本页最旧 mid, 本页最新 mid)。
    """
    new = 0
    users = {}
    oldest = newest = None
    newest_ts, newest_text = 0, ""
    newest_recall = newest_type = newest_uid = None
    newest_extra = None

    for m in msgs:
        r = parse_dm_message(conv_id, m)
        if not r:
            continue
        if upsert_message(conn, str(conv_id), r["mid"], r["sender"], r["content"],
                          r["time_str"], r["ts"], r["uid"], r["extra"],
                          type=r["type"], media_type=r["media_type"],
                          sub_type=r["sub_type"], recall=r["recall"],
                          ref_mid=r["ref_mid"], fids=r["fids"],
                          media_url=r.get("media_url"), cover_fid=r.get("cover_fid")):
            new += 1
        if r["uid"] and r["screen_name"]:
            users[r["uid"]] = r["screen_name"]

        v = int(r["mid"])
        if oldest is None or v < oldest:
            oldest = v
        if newest is None or v > newest:
            newest, newest_ts, newest_text = v, r["ts"], r["content"]
            newest_recall, newest_type, newest_uid = r["recall"], r["type"], r["uid"]
            newest_extra = r["extra"]

    if users:
        upsert_users(conn, [{"uid": k, "screen_name": v} for k, v in users.items()],
                     commit=False)
    conn.commit()

    if newest:
        touch_group_last(conn, str(conv_id), str(newest), newest_ts, newest_text,
                         system=is_system_row(newest_recall, newest_type, newest_uid, newest_extra))
    return new, oldest, newest


def save_page(conn, gid, msgs):
    """写一页消息，同时维护 users / group_members / 会话快照。

    返回 (新增条数, 本页最旧 mid, 本页最新 mid)。
    """
    new = 0
    users, members = {}, {}
    oldest = newest = None
    newest_ts, newest_text = 0, ""
    newest_recall = newest_type = newest_uid = None
    newest_extra = None

    for m in msgs:
        r = parse_message(gid, m)
        if not r:
            continue
        if upsert_message(conn, str(gid), r["mid"], r["sender"], r["content"],
                          r["time_str"], r["ts"], r["uid"], r["extra"],
                          type=r["type"], media_type=r["media_type"],
                          sub_type=r["sub_type"], recall=r["recall"],
                          ref_mid=r["ref_mid"], fids=r["fids"],
                          media_url=r.get("media_url"), cover_fid=r.get("cover_fid")):
            new += 1
        if r["uid"]:
            if r["screen_name"]:
                users[r["uid"]] = r["screen_name"]
            members[r["uid"]] = 1

        v = int(r["mid"])
        if oldest is None or v < oldest:
            oldest = v
        if newest is None or v > newest:
            newest, newest_ts, newest_text = v, r["ts"], r["content"]
            newest_recall, newest_type, newest_uid = r["recall"], r["type"], r["uid"]
            newest_extra = r["extra"]

    if users:
        upsert_users(conn, [{"uid": k, "screen_name": v} for k, v in users.items()],
                     commit=False)
    if members:
        upsert_members(conn, gid, [{"uid": k} for k in members], commit=False)
    conn.commit()

    if newest:
        touch_group_last(conn, str(gid), str(newest), newest_ts, newest_text,
                         system=is_system_row(newest_recall, newest_type, newest_uid, newest_extra))
    return new, oldest, newest


async def backfill_group(page, conn, gid: str, name: str, max_pages: int = MAX_PAGES_PER_GROUP,
                         until: str | None = None, on_page=None):
    """补历史：从已记录的最早位置继续往前翻，直到接口没有更早数据、
    碰到群的第一条消息（begin_mid）、达到页数上限，或翻过指定日期。

    on_page(dict) 每翻完一页回调一次；返回 False 表示中止。
    """
    st = get_sync(conn, gid)
    oldest_val = st.get("oldest_mid")
    if not oldest_val:
        oldest_val = conn.execute(
            "SELECT MIN(CAST(msg_key AS INTEGER)) FROM messages WHERE group_id=?", (gid,)
        ).fetchone()[0]
    if not oldest_val:
        return await sync_group(page, conn, gid, name, on_page=on_page)
    max_mid = int(oldest_val)
    begin_mid = int(st.get("begin_mid") or 0)
    total_new = 0

    for page_no in range(max_pages):
        url = (f"/webim/groupchat/query_messages.json?convert_emoji=1&query_sender=1"
               f"&count={PAGE_SIZE}&id={gid}&max_mid={max_mid}&source={SOURCE}&t={int(time.time() * 1000)}")
        data = await fetch_json(page, url)
        msgs = data.get("messages") or []
        if not msgs:
            print("    接口已无更早数据，历史到底了", flush=True)
            break

        page_oldest_ts = min(int(m.get("time") or 0) for m in msgs)
        n, oldest, _ = save_page(conn, gid, msgs)
        total_new += n
        touch_sync(conn, gid, oldest_mid=oldest, last_read_mid=data.get("last_read_mid"))

        if oldest >= max_mid:
            print("    没有更早的消息了", flush=True)
            break
        max_mid = oldest
        page_earliest = ts_to_str(page_oldest_ts)
        print(f"    补历史第 {page_no + 1} 页，新增 {total_new} 条（最早 {page_earliest}）",
              flush=True)
        if on_page and on_page({"gid": str(gid), "name": name, "page": page_no + 1,
                                "new": total_new, "oldest_ts": page_oldest_ts}) is False:
            print("    收到停止请求，本次补历史中断", flush=True)
            break
        if begin_mid and oldest <= begin_mid:
            print("    已到本群第一条消息，历史到底了", flush=True)
            break
        if until and page_earliest[:10] <= until:
            print(f"    已到达目标日期 {until}，本次停止", flush=True)
            break
        await asyncio.sleep(random.uniform(*PAGE_DELAY_RANGE))
    return total_new


async def sync_dm(backend, conn, uid: str, name: str, known_max: int = 0,
                  max_pages: int = MAX_PAGES_PER_GROUP, since_ts: int | None = None,
                  until: str | None = None, on_page=None):
    """翻页拉取一个单聊会话（从最新往旧翻）。

    单聊接口和群聊不同：/webim/2/direct_messages/conversation.json，
    游标参数是 max_id（不是 max_mid），返回体里是 direct_messages。
    max_id 是包含边界的：下一页会带上上一页最后那条，靠 msg_key 去重；
    若某页最旧 mid 没有前进（只剩边界那一条），说明到底了。

    known_max: 库里已有的最大消息 id（增量用）
    since_ts:  时间窗口下限（unix 秒）
    until:     日期下限 'YYYY-MM-DD'（补历史用）
    on_page:   每翻完一页回调一次；返回 False 表示中止
    """
    total_new = 0
    max_id = 0
    oldest_seen = None
    newest_seen = 0
    last_read = None

    for page_no in range(max_pages):
        url = (f"/webim/2/direct_messages/conversation.json?convert_emoji=1"
               f"&count={PAGE_SIZE}&uid={uid}&is_include_group=0"
               f"&source={SOURCE}&t={int(time.time() * 1000)}")
        if max_id:
            url += f"&max_id={max_id}"
        data = await fetch_json(backend, url)
        msgs = data.get("direct_messages") or []
        if not msgs:
            break
        if page_no == 0:
            last_read = data.get("last_read_mid")

        n, oldest, newest = save_dm_page(conn, uid, msgs)
        total_new += n
        newest_seen = max(newest_seen, newest or 0)
        if page_no == 0:
            seed_read_mid(conn, uid, top=newest, commit=False)

        if oldest_seen is not None and oldest is not None and oldest >= oldest_seen:
            break  # 没有更早的消息了
        oldest_seen = oldest
        max_id = oldest

        page_oldest_ts = conn.execute(
            "SELECT sort_ts FROM messages WHERE group_id=? AND msg_key=?",
            (uid, str(oldest))).fetchone()
        page_oldest_ts = int(page_oldest_ts[0]) if page_oldest_ts and page_oldest_ts[0] else 0
        print(f"    {name} 第 {page_no + 1} 页，新增 {total_new} 条"
              f"（最早 {ts_to_str(page_oldest_ts)}）", flush=True)
        if on_page and on_page({"gid": str(uid), "name": name, "page": page_no + 1,
                                "new": total_new, "oldest_ts": page_oldest_ts}) is False:
            print("    收到停止请求，同步中断", flush=True)
            break
        if known_max and oldest and int(oldest) <= int(known_max):
            break  # 追到库里已有的位置
        if since_ts and page_oldest_ts and page_oldest_ts <= since_ts:
            break
        if until and page_oldest_ts and ts_to_str(page_oldest_ts)[:10] <= until:
            break
        await asyncio.sleep(random.uniform(*PAGE_DELAY_RANGE))

    touch_sync(conn, uid,
               last_synced_mid=str(newest_seen) if newest_seen else None,
               last_read_mid=last_read)
    return total_new


async def sync_group(page, conn, gid: str, name: str, known_max: int = 0,
                     max_pages: int = MAX_PAGES_PER_GROUP, since_ts: int | None = None,
                     on_page=None):
    """翻页拉取一个群的最新消息（从最新往旧翻）。

    known_max: 本地水位——库里已入库消息的最大 mid。翻到某页最旧 mid ≤ 它就停，
               这一页已经在 save_page 里入库，水位以上的新消息全被覆盖（增量用）。
               不再掺撤回时间窗口：原地撤回变异由打开会话时的对账单独负责。
    since_ts:  时间窗口下限（unix 秒），只在没有水位（全新会话）时给，
               翻到比它更早的页即停（首次同步用）
    on_page:   每翻完一页回调一次；返回 False 表示中止
    """
    total_new = 0
    max_mid = 0  # 0 表示从最新开始
    oldest_seen = None
    newest_seen = 0
    last_read = None

    for page_no in range(max_pages):
        url = (f"/webim/groupchat/query_messages.json?convert_emoji=1&query_sender=1"
               f"&count={PAGE_SIZE}&id={gid}&max_mid={max_mid}&source={SOURCE}&t={int(time.time() * 1000)}")
        data = await fetch_json(page, url)
        msgs = data.get("messages") or []
        if not msgs:
            break
        if page_no == 0:
            # 服务端记录的已读位置，用来对齐本地未读
            last_read = data.get("last_read_mid")

        page_oldest_ts = min(int(m.get("time") or 0) for m in msgs)
        n, oldest, newest = save_page(conn, gid, msgs)
        total_new += n
        newest_seen = max(newest_seen, newest or 0)
        # 新会话首次同步：把第一页最新 mid 作为已读起点，避免把首次拉到的
        # 最近 7 天历史全部算成未读；后续新到的消息才会亮气泡。
        if page_no == 0:
            seed_read_mid(conn, gid, top=newest, commit=False)

        if oldest_seen == oldest:
            break  # 没有更早的消息了
        oldest_seen = oldest
        max_mid = oldest
        print(f"    {name} 第 {page_no + 1} 页，新增 {total_new} 条"
              f"（最早 {ts_to_str(page_oldest_ts)}）", flush=True)
        if on_page and on_page({"gid": str(gid), "name": name, "page": page_no + 1,
                                "new": total_new, "oldest_ts": page_oldest_ts}) is False:
            print("    收到停止请求，同步中断", flush=True)
            break
        # 停止条件只有 mid 水位：本页最旧 mid 已 ≤ 水位，说明水位以上的消息
        # 全在这一页或更早的页里，而这些页都已经被 save_page 入库。
        # 不再看墙上时钟，也不为撤回窗口额外多翻——那条变异交给打开会话对账。
        if known_max and oldest and oldest <= int(known_max):
            break
        if since_ts and page_oldest_ts and page_oldest_ts <= since_ts:
            break  # 已覆盖到时间窗口边界（仅全新会话用）
        await asyncio.sleep(random.uniform(*PAGE_DELAY_RANGE))

    touch_sync(conn, gid,
               last_synced_mid=str(newest_seen) if newest_seen else None,
               last_read_mid=last_read)
    return total_new


async def sync_meta(page, conn, gid: str):
    """群资料 + 群昵称：每群 2 个请求，比逐条查用户便宜得多。

    - query_group 给出 member_count / owner / create_time / begin_mid（本群第一条消息）
    - query_nick  一次返回全群「设置过群昵称」的人（uid → nick）
    """
    out = {"members": 0, "nicks": 0, "begin_mid": None}
    try:
        g = await fetch_json(
            page,
            f"/webim/query_group.json?is_pc=1&id={gid}&source={SOURCE}"
            f"&t={int(time.time() * 1000)}")
        if isinstance(g, dict) and g.get("result"):
            begin_mid = str(g.get("begin_mid") or "") or None
            update_group(conn, gid,
                         name=(g.get("name") or "").strip() or None,
                         member_count=g.get("member_count"),
                         owner=str(g.get("owner") or "") or None,
                         create_time=g.get("create_time"),
                         begin_mid=begin_mid)
            touch_sync(conn, gid, begin_mid=begin_mid)
            out["members"] = g.get("member_count") or 0
            out["begin_mid"] = begin_mid
    except Exception as e:
        print(f"    群资料获取失败（{type(e).__name__}），跳过", flush=True)

    try:
        nk = await fetch_json(
            page,
            f"/webim/groupchat/query_nick.json?gid={gid}&source={SOURCE}"
            f"&t={int(time.time() * 1000)}")
        items = [{"uid": i.get("uid"), "nick": (i.get("nick") or "").strip()}
                 for i in (nk.get("nick_infos") or []) if i.get("uid")]
        out["nicks"] = upsert_members(conn, gid, items)
    except Exception as e:
        print(f"    群昵称获取失败（{type(e).__name__}），跳过", flush=True)
    return out


async def sync_remarks(page, conn):
    """备注名（全局，不分群）：uid → remark + 拼音。"""
    try:
        rm = await fetch_json(
            page,
            f"/webim/query_remark.json?source={SOURCE}&t={int(time.time() * 1000)}")
        items = [{"uid": r.get("uid"), "remark": (r.get("remark") or "").strip(),
                  "remark_py": (r.get("qp") or r.get("jp") or "").strip()}
                 for r in (rm.get("remarks") or []) if r.get("uid")]
        return upsert_users(conn, items)
    except Exception as e:
        print(f"    备注名获取失败（{type(e).__name__}），跳过", flush=True)
        return 0


async def fix_names(page, conn, gid: str):
    """补全连昵称都没有的发送者（消息里只给了 UID 的情况）。

    现在只处理 sender 形如 'uid:xxx' 的记录，其余直接用接口返回的 screen_name 入库。
    """
    rows = conn.execute(
        "SELECT DISTINCT sender_id FROM messages WHERE group_id=? AND sender LIKE 'uid:%' "
        "AND sender_id IS NOT NULL AND sender_id <> ''", (gid,)).fetchall()
    fixed = 0
    for r in rows:
        uid = r["sender_id"]
        try:
            info = await fetch_json(
                page,
                f"/webim/2/users/show.json?uid={uid}&source={SOURCE}"
                f"&t={int(time.time() * 1000)}",
            )
            name = info.get("screen_name") or info.get("name")
            if name and name != uid:
                upsert_user(conn, uid, screen_name=name)
                fixed += 1
            await asyncio.sleep(0.4)
        except Exception:
            pass
    return fixed


async def _run(backend, mode, targets, until):
    """业务主体。backend 可以是 Playwright Page，也可以是 WeiboClient。

    内层保持 8 空格缩进（原本在 async with 里），故用 if 包一层，避免大范围改缩进。
    """
    global _TASK_DONE
    if backend is not None:
        convs = await list_conversations(backend)
        if not convs:
            print("未能获取会话列表（登录态可能失效）。直连模式请重新导出 cookies.json。")
            return 1

        conn = get_conn()
        apply_contacts(conn, convs)
        groups = [c for c in convs if c.get("kind") == "group"]
        if mode == "list":
            print(f"共 {len(convs)} 个会话（群聊 {len(groups)} / 单聊 {len(convs) - len(groups)}）：")
            for g in convs:
                n = conn.execute("SELECT COUNT(*) FROM messages WHERE group_id=?",
                                 (g["gid"],)).fetchone()[0]
                tag = "群" if g.get("kind") == "group" else "私"
                print(f"  [{tag}] {g['name']}  id={g['gid']}  "
                      f"成员={g.get('member_count') or '-'}  已存={n}条")
        elif mode == "sync":
            todo = convs
            if targets:
                todo = [g for g in convs if any(t in g["name"] for t in targets)]
                if not todo:
                    print("未找到指定会话，可用会话：", [g["name"] for g in convs])
                    return 1
            rn = await sync_remarks(backend, conn)
            print(f"[meta] 备注名 {rn} 条", flush=True)
            for g in todo:
                # 水位只用入库消息的最大 mid；不掺 sync_state.last_synced_mid（同步游标），
                # 两者混用正是增量漏拉的根源。last_read_mid 下面仍用于打印已读位置。
                known_max = conn.execute(
                    "SELECT COALESCE(MAX(CAST(msg_key AS INTEGER)), 0) FROM messages "
                    "WHERE group_id=?", (g["gid"],)).fetchone()[0]
                print(f"[sync] {g['name']} (id={g['gid']}) 已存最高 mid {known_max}，开始同步...",
                      flush=True)
                if g.get("kind") == "group":
                    meta = await sync_meta(backend, conn, g["gid"])
                    n = await sync_group(backend, conn, g["gid"], g["name"], known_max)
                    nf = await fix_names(backend, conn, g["gid"])
                else:
                    meta = {"nicks": 0}
                    n = await sync_dm(backend, conn, g["gid"], g["name"], known_max)
                    nf = 0
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                upsert_group(conn, g["gid"], g["name"], None, now, kind=g.get("kind"))
                st = get_sync(conn, g["gid"])
                total = conn.execute("SELECT COUNT(*) FROM messages WHERE group_id=?",
                                     (g["gid"],)).fetchone()[0]
                print(f"[done] {g['name']}: 本次新增 {n} 条，修正昵称 {nf} 人，"
                      f"群昵称 {meta['nicks']} 条，总计 {total} 条"
                      f"（已读位置 {st.get('last_read_mid') or '未知'}）", flush=True)
        elif mode == "backfill":
            todo = convs
            if targets:
                todo = [g for g in convs if any(t in g["name"] for t in targets)]
                if not todo:
                    print("未找到指定会话，可用会话：", [g["name"] for g in convs])
                    return 1
            for g in todo:
                earliest = conn.execute(
                    "SELECT MIN(time_str) FROM messages WHERE group_id=?", (g["gid"],)
                ).fetchone()[0]
                print(f"[backfill] {g['name']} 当前最早 {earliest}，开始往前补历史..."
                      + (f"（目标 {until}）" if until else ""), flush=True)
                if g.get("kind") == "group":
                    await sync_meta(backend, conn, g["gid"])
                    n = await backfill_group(backend, conn, g["gid"], g["name"],
                                             max_pages=1000 if until else MAX_PAGES_PER_GROUP,
                                             until=until)
                    nf = await fix_names(backend, conn, g["gid"])
                else:
                    n = await sync_dm(backend, conn, g["gid"], g["name"], 0,
                                      max_pages=1000 if until else MAX_PAGES_PER_GROUP,
                                      until=until)
                    nf = 0
                newest_earliest = conn.execute(
                    "SELECT MIN(time_str), COUNT(*) FROM messages WHERE group_id=?", (g["gid"],)
                ).fetchone()
                print(f"[done] {g['name']}: 本次补 {n} 条，修正昵称 {nf} 人，"
                      f"现在最早 {newest_earliest[0]}，总计 {newest_earliest[1]} 条", flush=True)
                if until:
                    reached = (newest_earliest[0] or "9999")[:10] <= until
                    if reached:
                        print(f"[完成] 已到达目标日期 {until}", flush=True)
                        _TASK_DONE = True
        else:
            print("用法: py sync.py [list|sync|backfill] [会话名...]")

        conn.close()
    return 0


async def _run_browser(mode, targets, until):
    """浏览器后端：Playwright 带窗口运行，仅在 cookie 失效、需要重新登录时用。"""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            str(USER_DATA), headless=False, viewport={"width": 1280, "height": 800},
            args=["--host-resolver-rules=MAP *.sogou.com 127.0.0.1"],
        )
        await context.route("**/*sogou*/**", lambda route: route.abort())
        await context.route("**/*baidu*/**", lambda route: route.abort())
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(CHAT_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(5000)
        try:
            return await _run(page, mode, targets, until)
        finally:
            await context.close()


async def _run_http(mode, targets, until):
    """直连后端：只读加密凭证（cookies.dat），全程不启动浏览器。"""
    from weibo_api import LoginRequired, WeiboClient

    client = None
    try:
        client = WeiboClient(verbose=True)
        return await _run(client, mode, targets, until)
    except LoginRequired as e:
        print(f"[登录态失效] {e}")
        print("        请运行： py app.py   （在桌面端界面里扫码登录，刷新本机登录凭证）")
        sys.exit(2)
    finally:
        if client is not None:
            client.save_cookies()


async def main():
    global _BACKFILL_UNTIL
    mode = sys.argv[1] if len(sys.argv) > 1 else "list"
    argv = sys.argv[2:] if len(sys.argv) > 1 else []

    until, targets = None, []
    use_browser = os.environ.get("WB_BACKEND") == "browser"
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--until" and i + 1 < len(argv):
            until = argv[i + 1]
            i += 2
        elif a == "--browser":
            use_browser = True
            i += 1
        elif a == "--http":
            use_browser = False
            i += 1
        else:
            targets.append(a)
            i += 1
    _BACKFILL_UNTIL = until

    if use_browser:
        code = await _run_browser(mode, targets, until)
    else:
        code = await _run_http(mode, targets, until)
    if code:
        sys.exit(code)


if __name__ == "__main__":
    if "--no-retry" in sys.argv:
        asyncio.run(main())
    else:
        for attempt in range(1, 21):
            try:
                asyncio.run(main())
                if _TASK_DONE or len(sys.argv) < 2 or sys.argv[1] in ("list", "sync"):
                    break
                if not _BACKFILL_UNTIL and sys.argv[1] == "backfill":
                    break  # 无目标日期时单次运行结束即停
            except SystemExit:
                raise
            except Exception as e:
                print(f"[retry {attempt}] 运行中断（{type(e).__name__}），8 秒后从断点续传……", flush=True)
                time.sleep(8)
