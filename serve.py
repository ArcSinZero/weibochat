"""本地客户端服务：启动后访问 http://localhost:8765 浏览聊天记录。

除查询外还提供：
- POST /api/sync       触发一次增量同步（界面右上角「同步」按钮），后台线程跑
- POST /api/send       发一条群文字消息（底部输入框）
- POST /api/read       清本地未读计数
"""

import hashlib
import html as html_mod
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urljoin
import urllib.request
import zipfile

from store import (DB_PATH, count_messages, daily_message_counts, get_conn, get_meta, get_message,
                   is_system_row, list_groups, list_senders, mark_revoked_by_mids,
                   mark_read as store_mark_read, messages_around,
                   owner_unread_counts, preview_map, seed_read_mid, unread_counts,
                   query_messages, quote_author_names, quote_target, revoked_mids, set_meta,
                   get_name_mode, set_name_mode, NAME_MODES,
                   touch_group_last, touch_sync, upsert_group,
                   upsert_message, upsert_members, upsert_user)
from paths import data_dir, resource_dir, app_root
import ai_agent
import ai_llm
import ai_tools
from version import APP_NAME, APP_VERSION
from weibo_api import LoginRequired, WeiboClient
import auth
import media
import qrlogin
import update_check

ROOT = Path(__file__).parent
VIEWER_DIR = resource_dir() / "viewer"
PORT = 8765

# 图片下载：共用一个客户端，加锁避免同一张图被并发下两次
_media_lock = threading.Lock()
_media_client_obj = None


def _media_client():
    global _media_client_obj
    if _media_client_obj is None:
        _media_client_obj = WeiboClient(verbose=False, min_interval=0)
    return _media_client_obj


def _first_fid(raw):
    if not raw:
        return None
    try:
        arr = json.loads(raw) if isinstance(raw, str) else raw
        return str(arr[0]) if arr else None
    except Exception:
        return None


RECENT_DAYS = 7      # 全新会话（本地一条消息都没有）首次拉最近 7 天
RECENT_MAX_PAGES = 20      # 阶段一单会话页数上限（20×50=1000 条保险丝）
HISTORY_MAX_PAGES = 2000   # 阶段二单会话页数上限（每页 50 条，2000 页=10 万条，可多轮续跑）


class SyncManager:
    """后台同步：启动自动同步只跑阶段一（拉新消息）；
    手动点「同步本会话」只对当前会话跑阶段二（补历史到会话开头）。

    进度口径：阶段一按已完成会话数；阶段二按页数占保险丝（2000 页）比例。
    """

    def __init__(self):
        self.running = False
        self.log = []
        self.last_result = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.state = {}

    # ---------- 生命周期 ----------

    def start(self, targets=None):
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.log = []
            self.last_result = None
            self.state = {
                "phase": "recent",
                "phaseLabel": "正在补齐会话历史" if targets else "正在拉取新消息",
                "percent": 0.0, "new": 0, "elapsed": 0, "etaSec": None,
                "current": "", "current_gid": "", "groups": [],
                "doneGroups": 0, "totalGroups": 0, "oldest_ts": None,
                # 本轮按会话累计的新入库条数：前端据此判断「当前群有新消息落库」，
                # 不必等整轮同步跑完才重刷正文
                "written": {},
            }
        self._stop.clear()
        threading.Thread(target=self._worker, args=(targets,), daemon=True).start()
        return True

    def cancel(self):
        if not self.running:
            return False
        self._stop.set()
        return True

    def wait_stopped(self, timeout=10.0):
        """等同步线程真正退出（登出/清理前必须等，否则数据库文件还开着删不掉）。"""
        deadline = time.time() + timeout
        while self.running and time.time() < deadline:
            time.sleep(0.1)
        return not self.running

    def status(self):
        with self._lock:
            st = dict(self.state)
            st["log"] = self.log[-3:]
            st["result"] = self.last_result
            st["running"] = self.running
        return st

    def _worker(self, targets):
        try:
            total = self._sync_thread(targets)
            stopped = self._stop.is_set()
            self.last_result = {"ok": True, "new": total,
                                "stopped": stopped,
                                "at": datetime.now().strftime("%H:%M:%S")}
            self.log.append(("已停止，本次新增 %d 条" if stopped else "完成，共新增 %d 条") % total)
            with self._lock:
                self.state["phase"] = "stopped" if stopped else "done"
                self.state["phaseLabel"] = "已停止" if stopped else "同步完成"
                if not stopped:
                    self.state["percent"] = 100.0
        except Exception as e:
            name = type(e).__name__
            msg = f"登录态失效：{e}，请重新登录" if name == "LoginRequired" else f"出错：{name}: {e}"
            if name == "LoginRequired":
                notify_login_expired(str(e))
            self.log.append(msg)
            self.last_result = {"ok": False, "error": str(e)}
            traceback.print_exc()
            try:
                with open(ROOT / "_sync_error.log", "w", encoding="utf-8") as f:
                    traceback.print_exc(file=f)
            except Exception:
                pass
            with self._lock:
                self.state["phaseLabel"] = "同步失败"
        finally:
            self.running = False

    # ---------- 进度 ----------

    def _refresh(self, conn, groups, phase, current, started, done_groups=None):
        now = time.time()
        cov = []
        for g in groups:
            row = conn.execute(
                "SELECT MIN(sort_ts), COUNT(*) FROM messages WHERE group_id=?",
                (g["gid"],)).fetchone()
            mn, cnt = (row[0] or 0), (row[1] or 0)
            days = (now - mn) / 86400.0 if mn else 0.0
            cov.append({"name": g["name"], "days": round(days, 1), "count": cnt})

        # 阶段一按已完成会话数；阶段二的百分比由 on_page 钩子按页数更新
        done = done_groups if done_groups is not None else 0
        percent = 100.0 * (done / max(len(groups), 1))
        labels = {"recent": "正在拉取新消息",
                  "first2": "首次同步 · 拉取最近 2 小时",
                  "first7": "首次同步 · 补齐最近 7 天",
                  "history": "正在补齐会话历史"}
        label = labels.get(phase, "正在拉取新消息")
        with self._lock:
            self.state.update({
                "phase": phase, "phaseLabel": label,
                "percent": round(min(percent, 99.9), 1),
                "elapsed": int(now - started), "etaSec": None,
                "current": current, "groups": cov,
                "doneGroups": done, "totalGroups": len(groups),
            })

    # ---------- 主体 ----------

    def _sync_thread(self, targets):
        import asyncio

        from weibo_api import WeiboClient
        from store import upsert_group
        from sync import (apply_contacts, backfill_group, fix_names, list_conversations,
                          sync_dm, sync_group, sync_meta, sync_remarks)

        client = WeiboClient(verbose=False)
        conn = get_conn()
        started = time.time()

        now_ts = int(time.time())

        def anchor_of(g):
            """阶段一锚点，返回 (水位 mid, 时间下限)。

            水位取 sync_state.last_synced_mid：由 sync_group/sync_dm 翻页结束时
            写入，也会在「推送全程健康」时由 _advance_push_cursor 每 30 分钟推进
            到本地 MAX(msg_key)（断过线则本进程冻结推进）。它只记录「已确认
            连续」的位置，不像本地 MAX 那样会被刚连上推送的一条新消息抬高。
            以前图省事直接取本地 MAX(msg_key)，程序一打开推送就把最新一条先写
            进库，MAX 立刻被抬到断档上方，同步翻一两页就撞水位停住，中间空档
            （关掉期间的消息）永远补不回来 —— 这正是「打开后又没同步到昨天
            最后消息」的根因。

            没有游标（全新会话）时才退回最近 N 天时间窗：这时本地没有消息
            可当锚点。有游标时一律不看墙上时钟，避免时钟错位导致漏拉。
            """
            gid = g["gid"]
            row = conn.execute(
                "SELECT last_synced_mid FROM sync_state WHERE gid=?", (gid,)).fetchone()
            raw = row[0] if row else None
            water = int(raw) if raw and str(raw).isdigit() else 0
            if water:
                return water, None
            return 0, now_ts - RECENT_DAYS * 86400

        base_new = [0]
        prev = {}

        def make_hook(phase, groups, done=None):
            def hook(info):
                gid = info["gid"]
                delta = info["new"] - prev.get(gid, 0)
                prev[gid] = info["new"]
                with self._lock:
                    if delta > 0:
                        base_new[0] += delta
                        self.state["new"] = base_new[0]
                        # 按会话累计写入条数，供前端「边补边刷」判断当前群是否有新消息
                        w = self.state["written"]
                        w[gid] = w.get(gid, 0) + delta
                    self.state["current_gid"] = gid
                    # 当前翻到的最早一条消息的日期，让进度条显示「补到哪天了」
                    if info.get("oldest_ts"):
                        self.state["oldest_ts"] = int(info["oldest_ts"])
                    if phase == "history":
                        # 手动补历史：按页数占保险丝比例给个大致进度
                        self.state["percent"] = round(
                            min(99.9, 100.0 * info.get("page", 0) / HISTORY_MAX_PAGES), 1)
                self._refresh(conn, groups, phase, info["name"], started, done)
                return not self._stop.is_set()
            return hook

        async def job():
            convs = await list_conversations(client)
            if targets:
                convs = [g for g in convs if any(t in g["name"] for t in targets)]
            if not convs:
                raise RuntimeError("没有匹配的会话")

            # —— 手动「同步本会话」：只跑阶段二（补历史到会话开头），单会话 ——
            if targets:
                names = "、".join(g["name"] for g in convs)
                self.log.append(f"手动补历史：{names}（最多 {HISTORY_MAX_PAGES} 页，"
                                f"没拉完下次接着续）")
                self._refresh(conn, convs, "history", "", started)
                for g in convs:
                    if self._stop.is_set():
                        break
                    prev[g["gid"]] = 0
                    if g.get("kind") == "group":
                        await backfill_group(client, conn, g["gid"], g["name"],
                                             max_pages=HISTORY_MAX_PAGES,
                                             on_page=make_hook("history", convs))
                        await fix_names(client, conn, g["gid"])
                    else:
                        await sync_dm(client, conn, g["gid"], g["name"], 0,
                                      max_pages=HISTORY_MAX_PAGES,
                                      on_page=make_hook("history", convs))
                    self._refresh(conn, convs, "history", g["name"], started)
                    self.log.append(f"历史：{g['name']} 本轮补完")
                return base_new[0]

            # —— 启动自动同步：只跑阶段一（拉新消息，全部会话） ——
            apply_contacts(conn, convs)

            n_grp = sum(1 for g in convs if g.get("kind") == "group")
            n_empty = sum(1 for g in convs
                          if not conn.execute(
                              "SELECT 1 FROM messages WHERE group_id=? LIMIT 1",
                              (g["gid"],)).fetchone())
            self._refresh(conn, convs, "recent", "", started, 0)
            self.log.append(f"共 {len(convs)} 个会话（群聊 {n_grp}、单聊 {len(convs) - n_grp}）；"
                            f"{n_empty} 个新会话拉最近 {RECENT_DAYS} 天，"
                            f"其余从上次同步游标增量")

            # 备注名是全局的，一轮只需拉一次
            if not self._stop.is_set():
                n_rm = await sync_remarks(client, conn)
                if n_rm:
                    self.log.append(f"已同步备注名 {n_rm} 条")

            # 阶段一：按会话逐个拉新消息。anchor_getter(g) 返回 (水位 mid, 时间下限)，
            # 决定每个会话从哪里拉、到哪里停。
            def labels_short(phase):
                return {"first2": "近2小时", "first7": "近7天"}.get(phase, "新消息")

            async def recent_pass(phase, anchor_getter):
                for idx, g in enumerate(convs):
                    if self._stop.is_set():
                        break
                    prev[g["gid"]] = 0
                    known, since = anchor_getter(g)
                    if g.get("kind") == "group":
                        await sync_meta(client, conn, g["gid"])
                        await sync_group(client, conn, g["gid"], g["name"], known,
                                         max_pages=RECENT_MAX_PAGES, since_ts=since,
                                         on_page=make_hook(phase, convs, idx))
                    else:
                        # 单聊：没有群资料/群昵称，只有消息本身
                        await sync_dm(client, conn, g["gid"], g["name"], known,
                                      max_pages=RECENT_MAX_PAGES, since_ts=since,
                                      on_page=make_hook(phase, convs, idx))
                    upsert_group(conn, g["gid"], g["name"], None,
                                 datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                 kind=g.get("kind"))
                    self._refresh(conn, convs, phase, g["name"], started, idx + 1)
                    self.log.append(f"{labels_short(phase)}：{g['name']} 完成")

            # —— 首次同步（库里一条消息都没有）：先对全部会话拉最近 2 小时，
            # 让界面尽快有内容可看（换 phase 会触发前端刷新渲染），
            # 然后再对全部会话补齐最近 7 天。 ——
            # 两轮都必须忽略水位（known=0）：第一轮库本来就空；第二轮若传水位，
            # 第一页就会判定追到已知位置直接停，近 7 天补齐形同虚设。
            # 只靠时间下限控制停止，靠 msg_key 去重，重复消息不会重复入库。
            msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            first_run = msg_count == 0
            print(f"[sync] 分支判定：库里 {msg_count} 条消息 → "
                  f"{'首次两轮（近 2 小时 + 近 7 天）' if first_run else '日常增量'}", flush=True)
            if first_run:
                self.log.append(f"首次同步：{len(convs)} 个会话先拉最近 2 小时，"
                                f"随后补齐最近 {RECENT_DAYS} 天")
                print(f"[sync] 首次同步·第 1 轮：近 2 小时（{len(convs)} 个会话）", flush=True)
                await recent_pass("first2", lambda g: (0, now_ts - 2 * 3600))
                if not self._stop.is_set():
                    self.log.append("近 2 小时拉取完成，继续补齐最近 7 天")
                    print(f"[sync] 首次同步·第 2 轮：近 {RECENT_DAYS} 天（忽略水位）",
                          flush=True)
                    await recent_pass("first7", lambda g: (0, now_ts - RECENT_DAYS * 86400))
                    print("[sync] 首次同步·第 2 轮完成", flush=True)
                else:
                    print("[sync] 收到停止请求，跳过近 7 天补齐", flush=True)
            else:
                # 日常增量：唯一锚点是「上次同步真正翻到的位置」last_synced_mid。
                # 不能用本地 MAX(msg_key)：程序一打开实时推送就先把最新一条写进库，
                # 本地 MAX 被抬到断档上方，同步翻一两页就撞水位停住、中间空档永远漏。
                # 游标只在同步翻页结束时推进，不掺墙上时钟。
                print("[sync] 日常增量：以上次同步游标为水位回补", flush=True)
                await recent_pass("recent", anchor_of)

            return base_new[0]

        try:
            return asyncio.run(job())
        finally:
            client.save_cookies()
            conn.close()


SYNC = SyncManager()


# ---------- 实时推送（CometD 长轮询） ----------
#
# 网页版收消息靠推送，不是轮询。这里复刻同一条通道：
# 收到推送 → 直接入库 → 通过 SSE 推给界面，前端一个请求都不用发。

class Hub:
    """SSE 订阅者广播。未读由本地 read_mid 游标推导，重启不丢。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._subs = set()

    def subscribe(self):
        q = queue.Queue(maxsize=500)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def broadcast(self, kind, **kw):
        item = {"kind": kind}
        item.update(kw)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(item)
            except queue.Full:
                pass


HUB = Hub()


# —— 登录态失效信号 ——
# 后台同步、实时推送、撤回对账、微博 OG 各自检测到 LoginRequired 后都汇聚到这里：
# 一次登录周期内只停后台任务 + 向所有窗口广播一次，避免重复弹窗与无意义重试。
# 扫码拿到新凭证后复位。
_LOGIN_EXPIRED_LOCK = threading.Lock()
_LOGIN_EXPIRED = False


def login_expired():
    with _LOGIN_EXPIRED_LOCK:
        return _LOGIN_EXPIRED


def reset_login_expired():
    global _LOGIN_EXPIRED
    with _LOGIN_EXPIRED_LOCK:
        _LOGIN_EXPIRED = False


def notify_login_expired(reason=""):
    """后台判定登录失效：停同步/推送/对账，并通过 SSE 通知界面弹扫码。"""
    global _LOGIN_EXPIRED, _RECONCILE_CLIENT
    with _LOGIN_EXPIRED_LOCK:
        if _LOGIN_EXPIRED:
            return False
        _LOGIN_EXPIRED = True
    msg = str(reason or "登录态已失效，请重新扫码登录")
    print(f"[login] 检测到登录失效：{msg}", flush=True)
    try:
        SYNC.cancel()
    except Exception:
        pass
    _stop_realtime()
    try:
        with _RECONCILE_CLIENT_LOCK:
            _RECONCILE_CLIENT = None
    except Exception:
        pass
    HUB.broadcast("login_expired", reason=msg)
    return True


# —— 新消息 → 托盘闪烁 ——
# serve 不依赖 tray/app：桌面入口把回调注册进来，这里只负责在「他人新消息」
# 入库后通知一声。回调在实时推送线程被调用，切 UI 线程由实现方（Tray）自己做。
NEW_MESSAGE_HOOK = None        # fn(from_other: bool)


def set_new_message_hook(fn):
    """注册新消息回调；fn(from_other) 在实时推送线程调用。"""
    global NEW_MESSAGE_HOOK
    NEW_MESSAGE_HOOK = fn


def _notify_new_message(from_other=True):
    fn = NEW_MESSAGE_HOOK
    if fn is None:
        return
    try:
        fn(bool(from_other))
    except Exception:
        pass                    # 托盘提示失败不能影响消息入库/广播


# —— 撤回对账：实时 331 帧之外的兜底 ——
# 实测：微博撤回会向 CometD 推 sub_type=331 帧（info.ids 带被撤回的 mid），
# 已由 on_push 直接处理、秒级划删除线。但历史查询里原 mid 被改写成 344 的
# 情况仍可能存在（331 丢帧、当时离线），所以保留「打开会话」时后台拉最近
# 一页历史对账：save_page → upsert 登记 → 广播 recall。
_RECONCILE_MIN_GAP = 20          # 同一群两次对账最小间隔（秒），避免频繁请求触发风控
_RECONCILE_LAST = {}             # gid -> 上次对账时间戳（monotonic）
_RECONCILE_LOCK = threading.Lock()
_RECONCILE_CLIENT = None
_RECONCILE_CLIENT_LOCK = threading.Lock()
RECONCILE_PAGES = 1              # 只拉最近 1 页（约 20 条），覆盖撤回窗口足够


def _reconcile_client():
    global _RECONCILE_CLIENT
    with _RECONCILE_CLIENT_LOCK:
        if _RECONCILE_CLIENT is None:
            _RECONCILE_CLIENT = WeiboClient(verbose=False, min_interval=0)
        return _RECONCILE_CLIENT


def reconcile_recalls(group_id, force=False):
    """后台对账一个群最近的撤回状态。

    拉最近 1 页历史 → save_page（ upsert 会把服务端已变 344 的登记到
    revoked_local）→ 若本次新增了撤回标记，广播 recall 让前端按 mid 就地
    划删除线。失败静默，绝不影响查看消息。节流由调用方传入的 force 控制。
    """
    import time as _time
    gid = str(group_id or "")
    if not gid or not auth.local_status():
        return
    now = _time.monotonic()
    with _RECONCILE_LOCK:
        last = _RECONCILE_LAST.get(gid, 0)
        if not force and now - last < _RECONCILE_MIN_GAP:
            return
        _RECONCILE_LAST[gid] = now

    def _work():
        try:
            from sync import save_page
            client = _reconcile_client()
            url = (f"/webim/groupchat/query_messages.json?convert_emoji=1&query_sender=1"
                   f"&count=20&id={gid}&max_mid=0&source=209678993"
                   f"&t={int(_time.time() * 1000)}")
            data = client.get(url)
            msgs = (data or {}).get("messages") or []
            if not msgs:
                return
            conn = get_conn()
            try:
                before = set(revoked_mids(conn, gid))
                save_page(conn, gid, msgs)
                after = set(revoked_mids(conn, gid))
                newly = after - before
            finally:
                conn.close()
            if newly:
                print(f"[reconcile] {gid} 新增撤回标记 {sorted(newly)}", flush=True)
                for mid in newly:
                    HUB.broadcast("recall", group_id=gid, mid=str(mid),
                                  unread=unread_map(), owner_unread=owner_unread_map())
        except LoginRequired as e:
            print(f"[reconcile] {gid} 登录态失效：{e}", flush=True)
            notify_login_expired(str(e))
        except Exception as e:      # 对账失败不能影响查看消息
            print(f"[reconcile] {gid} 失败：{type(e).__name__}: {e}", flush=True)

    threading.Thread(target=_work, name=f"reconcile-{gid[:8]}", daemon=True).start()


def unread_map():
    """各群未读数：read_mid 之后、非系统、非自己发言的消息。"""
    conn = get_conn()
    try:
        return unread_counts(conn, _self_uid())
    except Exception:
        return {}
    finally:
        conn.close()


def owner_unread_map():
    """各群未读中群主真实发言的条数（红气泡）。"""
    conn = get_conn()
    try:
        return owner_unread_counts(conn, _self_uid())
    except Exception:
        return {}
    finally:
        conn.close()


def mark_read(gid):
    """把本地已读游标推进到该会话最新 mid；不回写微博服务端。"""
    conn = get_conn()
    try:
        store_mark_read(conn, gid)
    finally:
        conn.close()


def pins_list(conn):
    """置顶群列表（meta 表 pinned_groups，JSON 数组，按置顶先后排序）。"""
    try:
        return [str(p) for p in json.loads(get_meta(conn, "pinned_groups", "[]") or "[]")]
    except Exception:
        return []


def set_pin(gid, pinned):
    """置顶 / 取消置顶一个群，返回最新的置顶列表。"""
    gid = str(gid or "")
    if not gid:
        return []
    conn = get_conn()
    try:
        pins = pins_list(conn)
        if pinned and gid not in pins:
            pins.append(gid)
        elif not pinned and gid in pins:
            pins.remove(gid)
        set_meta(conn, "pinned_groups", json.dumps(pins))
        return pins
    finally:
        conn.close()


def owner_alert_off(conn):
    """关掉了「群主发言提示」的群（meta 表 owner_alert_off，JSON 数组）。"""
    try:
        return [str(p) for p in json.loads(get_meta(conn, "owner_alert_off", "[]") or "[]")]
    except Exception:
        return []


def set_owner_alert(gid, enabled):
    """开/关某个群的群主未读红气泡，返回最新的「已关闭」列表。"""
    gid = str(gid or "")
    conn = get_conn()
    try:
        off = owner_alert_off(conn)
        if not gid:
            return off
        if enabled and gid in off:
            off.remove(gid)
        elif not enabled and gid not in off:
            off.append(gid)
        set_meta(conn, "owner_alert_off", json.dumps(off))
        return off
    finally:
        conn.close()


def folded_list(conn):
    """被折叠的会话 gid 列表（meta 表 folded_groups，JSON 数组）。"""
    try:
        return [str(p) for p in json.loads(get_meta(conn, "folded_groups", "[]") or "[]")]
    except Exception:
        return []


def set_folded(gid, folded):
    """折叠 / 取消折叠一个会话，返回最新的已折叠列表。"""
    gid = str(gid or "")
    conn = get_conn()
    try:
        folded_ids = folded_list(conn)
        if not gid:
            return folded_ids
        if folded and gid not in folded_ids:
            folded_ids.append(gid)
        elif not folded and gid in folded_ids:
            folded_ids.remove(gid)
        set_meta(conn, "folded_groups", json.dumps(folded_ids))
        return folded_ids
    finally:
        conn.close()


_RT = {"client": None, "rt": None, "lock": threading.Lock()}

# 推送水位推进游标：连接健康时，每隔一段时间把各会话「本地入库的最大 mid」
# 写进 sync_state.last_synced_mid。下次启动同步以它为水位，只需补关掉期间的消息，
# 不再把开着时已由推送入库的那段整段重扫；节流窗口本身就是向前覆盖的冗余。
# 但一旦推送断过线，本地 mid 序列可能有缺口、且重连不补历史，此时必须冻结推进，
# 把游标留在旧位置，交给下次启动同步多翻一段兜住缺口。
_PUSH_CURSOR_FLUSH_SEC = 1800       # 每 30 分钟推进一次
_PUSH_CURSOR_BOOT_GRACE = 300       # 启动后 5 分钟内不推进：让启动同步跑完，也避免刚连上的推送抢跑
_PUSH_CURSOR = {"boot": time.monotonic(), "last": {}, "dirty": False, "lock": threading.Lock()}


def _advance_push_cursor(gid):
    """健康推送的定时水位推进。由 on_push / on_push_dm 在入库成功后调用。

    全部条件同时满足才推进：本进程推送未断过线、已过启动宽限期、距本会话
    上次推进达到节流间隔、当前连接在线、同步未在跑。推进值取该会话本地
    MAX(msg_key)，且只在比现有游标更新时才写（游标只能前进）。
    """
    now = time.monotonic()
    with _PUSH_CURSOR["lock"]:
        if _PUSH_CURSOR["dirty"]:
            return
        if now - _PUSH_CURSOR["boot"] < _PUSH_CURSOR_BOOT_GRACE:
            return
        last = _PUSH_CURSOR["last"].get(gid, 0)
        if now - last < _PUSH_CURSOR_FLUSH_SEC:
            return
        _PUSH_CURSOR["last"][gid] = now      # 占位，避免并发重复推进
    rt = _RT["rt"]
    if rt is None or not rt.status().get("connected") or SYNC.running:
        return
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT MAX(CAST(msg_key AS INTEGER)) FROM messages WHERE group_id=?",
            (str(gid),)).fetchone()
        top = int(row[0]) if row and row[0] else 0
        cur = conn.execute(
            "SELECT last_synced_mid FROM sync_state WHERE gid=?", (str(gid),)).fetchone()
        old = int(cur[0]) if cur and cur[0] and str(cur[0]).isdigit() else 0
        if top > old:
            touch_sync(conn, gid, last_synced_mid=str(top))
            print(f"[push-cursor] {gid} 游标 {old} → {top}", flush=True)
    except Exception as e:
        print(f"[push-cursor] {gid} 推进失败：{type(e).__name__}: {e}", flush=True)
    finally:
        conn.close()


def _ts_to_str(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _is_revoked_local(conn, gid, mid):
    """这个 mid 是否已登记为「原地撤回」（用来判断是不是本次新发生的撤回）。"""
    return conn.execute(
        "SELECT 1 FROM revoked_local WHERE group_id=? AND msg_key=?",
        (gid, mid)).fetchone() is not None


def on_push_dm(payload):
    """单聊推送 → 入库 → 广播。

    推送帧的结构随版本变过：正文可能挂在 info 里，也可能直接摊在顶层，
    这里都试一下；拿不到 sender/recipient 就放弃（宁可不处理也不要写脏数据）。
    """
    info = payload.get("info") or {}
    m = info if (info.get("id") or info.get("idstr")) else payload
    sid = str(m.get("sender_id") or "")
    rid = str(m.get("recipient_id") or "")
    me = _self_uid()
    if not (sid and rid and me):
        return
    conv = rid if sid == me else sid      # 会话 id = 对方 uid

    from sync import parse_dm_message
    r = parse_dm_message(conv, m)
    if not r or not r["content"].strip():
        return

    added = False
    from_other = False      # 他人发来的（自己发的推送回来不闪）
    name = ""
    conn = get_conn()
    try:
        row = conn.execute("SELECT kind, name FROM groups WHERE group_id=?",
                           (conv,)).fetchone()
        if row:
            name = row["name"] or ""
            if row["kind"] != "user":
                conn.execute("UPDATE groups SET kind='user' WHERE group_id=?", (conv,))
        else:
            upsert_group(conn, conv, r["sender"] or conv, commit=False, kind="user")
        added = upsert_message(conn, conv, r["mid"], r["sender"], r["content"],
                               r["time_str"], r["ts"], r["uid"], r["extra"],
                               type=r["type"], media_type=r["media_type"],
                               sub_type=r["sub_type"], recall=r["recall"])
        if added:
            # 新会话的第一条推送：游标定在这条之前，使这条及后续消息可计未读，
            # 同时后续首次同步的历史不会被整批算成未读。
            try:
                seed_read_mid(conn, conv, top=max(0, int(r["mid"]) - 1), commit=False)
            except (TypeError, ValueError):
                pass
            if r["uid"]:
                upsert_user(conn, r["uid"], screen_name=r["screen_name"], commit=False)
            touch_group_last(conn, conv, r["mid"], r["ts"], r["content"], commit=False,
                             system=is_system_row(r.get("recall"), r.get("type"),
                                                  r.get("uid"), r.get("extra")))
            if sid != me:      # 自己发的私聊推送回来不加未读
                # 系统提示仍入库/展示，但不算需要闪托盘的新聊天消息。
                # extra.sys_type 已并入统一口径；原始推送帧的扁平 sys_type 再兜一层。
                system = (is_system_row(r.get("recall"), r.get("type"),
                                        r.get("uid"), r.get("extra"))
                          or bool(m.get("sys_type")))
                from_other = not system
        conn.commit()
    finally:
        conn.close()

    if not added:
        return
    _advance_push_cursor(conv)   # 健康推送定时推进游标（内部带节流/断线校验）
    _notify_new_message(from_other)
    print(f"[realtime] 新私聊 {name or conv} / mid={r['mid']} / {r['sender']}", flush=True)
    msg = {"id": 0, "group_id": conv, "msg_key": r["mid"], "sender": r["sender"],
           "sender_id": r["uid"], "display_name": r["sender"], "content": r["content"],
           "time_str": r["time_str"], "sort_ts": r["ts"], "extra": r["extra"],
           "type": r["type"], "media_type": r["media_type"], "recall": r["recall"],
           "fids": r.get("fids"), "media_url": r.get("media_url"),
           "cover_fid": r.get("cover_fid")}
    attach_link_previews([msg])   # 命中缓存则首帧直出卡片，否则前端 hydrate 兜底
    HUB.broadcast(
        "message", group_id=conv, group_name=name, unread=unread_map(),
        owner_unread=owner_unread_map(), msg=msg)


def _on_group_recall_event(payload, info, gid):
    """处理群撤回事件帧（sub_type=331）：info.ids 里是被撤回消息的原始 mid。

    这种帧没有正文、info 里也没有 id，旧代码走到 parse_message 直接被丢弃，
    只能靠 20s 后的对账才发现。这里直接按 mid 登记撤回并广播，前端秒级划线。
    返回 True 表示已作为撤回事件处理，调用方不要再把这帧当普通消息解析。
    """
    sub = payload.get("sub_type")
    if sub is None:
        sub = info.get("sub_type")
    if str(sub) != "331":
        return False
    op = payload.get("op_type")
    if op is None:
        op = info.get("op_type")
    if op is not None and str(op) != "1":     # op_type=1 才是撤回
        return False

    raw_ids = info.get("ids")
    if raw_ids is None:
        raw_ids = payload.get("ids")
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    if not isinstance(raw_ids, (list, tuple)):
        return False
    mids = []
    for raw in raw_ids:
        mid = str(raw).strip()
        if mid.isdigit() and mid not in mids:
            mids.append(mid)
    if not mids:
        return False

    name = info.get("group_name") or ""
    conn = get_conn()
    try:
        newly = mark_revoked_by_mids(conn, gid, mids)
        conn.commit()
    finally:
        conn.close()
    if newly:
        print(f"[realtime] 331 撤回 {name or gid} / {newly}", flush=True)
        for mid in newly:
            HUB.broadcast("recall", group_id=gid, mid=mid,
                          unread=unread_map(), owner_unread=owner_unread_map())
    return True


def on_push(payload):
    """推送帧 → 入库 → 广播给界面。"""
    typ = payload.get("type")
    if typ == "dm_common":        # 单聊/官方账号推送
        on_push_dm(payload)
        return
    if typ != "groupchat":
        # 331 撤回帧的 type 偶有变体，不能只靠 groupchat 分支接住
        _info = payload.get("info") or {}
        _gid = str(_info.get("gid") or payload.get("gid") or "")
        if _gid and _on_group_recall_event(payload, _info, _gid):
            return
        HUB.broadcast("event", event={"type": typ, "sub_type": payload.get("sub_type")})
        return

    info = payload.get("info") or {}
    gid = str(info.get("gid") or payload.get("gid") or "")
    if not gid:
        return
    if _on_group_recall_event(payload, info, gid):   # 331：按 mid 就地撤回
        return
    from sync import parse_message
    r = parse_message(gid, info)
    if not r:
        return

    # 群事件（清除未读 332、成员变动 331 等）不带正文，不能当消息入库
    if not (r["content"].strip() or info.get("fids")):
        HUB.broadcast("group_event", group_id=gid, sub_type=payload.get("sub_type"))
        return

    name = info.get("group_name") or ""
    added = False
    from_other = False          # 他人发的（自己发的推送回来不闪）
    revoked_inplace = False     # 原地撤回：同 mid 的原文被服务端改写成 344
    conn = get_conn()
    try:
        upsert_group(conn, gid, name, commit=False)
        # 原地撤回的判定：upsert 前这个 mid 还没在 revoked_local 里，upsert 后出现了，
        # 说明本次推送把库里原文就地改写成 344。只有这种「本次新登记」才广播，
        # 重复推送同一条 344 不会再惊动界面。
        was_revoked = _is_revoked_local(conn, gid, r["mid"])
        added = upsert_message(conn, gid, r["mid"], r["sender"], r["content"],
                               r["time_str"], r["ts"], r["uid"], r["extra"],
                               type=r["type"], media_type=r["media_type"],
                               sub_type=r["sub_type"], recall=r["recall"],
                               ref_mid=r["ref_mid"], fids=r["fids"],
                               media_url=r.get("media_url"), cover_fid=r.get("cover_fid"))
        if (not added and not was_revoked and r["type"] == 344 and
                _is_revoked_local(conn, gid, r["mid"])):
            revoked_inplace = True
        if added:
            try:
                seed_read_mid(conn, gid, top=max(0, int(r["mid"]) - 1), commit=False)
            except (TypeError, ValueError):
                pass
            if r["uid"]:
                upsert_user(conn, r["uid"], screen_name=r["screen_name"], commit=False)
                upsert_members(conn, gid, [{"uid": r["uid"]}], commit=False)
            touch_group_last(conn, gid, r["mid"], r["ts"], r["content"], commit=False,
                             system=is_system_row(r.get("recall"), r.get("type"), r.get("uid"),
                                                  r.get("extra")))
            # 自己发的消息也会通过推送回来，不应该给自己加未读；
            # 系统提示同样入库/展示，但不触发托盘闪烁。
            if not (r["uid"] and r["uid"] == _self_uid()):
                from_other = not is_system_row(r.get("recall"), r.get("type"),
                                               r.get("uid"), r.get("extra"))
        conn.commit()
    finally:
        conn.close()

    if added:
        _advance_push_cursor(gid)   # 健康推送定时推进游标（内部带节流/断线校验）
    if not added:
        if revoked_inplace:
            # 原文被服务端就地改写成撤回提示，upsert 是「非新增」→ 旧代码在这里直接
            # return、不广播任何事件，界面只能等重启重新拉消息才显示删除线。
            # 补发 recall 事件，让前端按 mid 当场把那条原消息标记成已撤回。
            print(f"[realtime] 原地撤回 {name or gid} / {r['mid']}", flush=True)
            HUB.broadcast("recall", group_id=gid, mid=r["mid"],
                          unread=unread_map(), owner_unread=owner_unread_map())
        return
    _notify_new_message(from_other)
    print(f"[realtime] 新消息 {name or gid} / mid={r['mid']} / {r['sender']}", flush=True)
    # 广播必须带上 fids/media_url/cover_fid：前端实时 append 渲染靠它们判断
    # hasMedia（hasMedia=false 的图片会退化成「图片 分享图片」文字占位，
    # 重启后从库里读才恢复图片——推送入库是完整的，只是这里漏传）
    msg = {"id": 0, "group_id": gid, "msg_key": r["mid"], "sender": r["sender"],
           "sender_id": r["uid"], "display_name": r["sender"], "content": r["content"],
           "time_str": r["time_str"], "sort_ts": r["ts"], "extra": r["extra"],
           "type": r["type"], "media_type": r["media_type"], "recall": r["recall"],
           "fids": r["fids"], "media_url": r.get("media_url"),
           "cover_fid": r.get("cover_fid")}
    attach_link_previews([msg])   # 命中缓存则首帧直出卡片，否则前端 hydrate 兜底
    HUB.broadcast(
        "message", group_id=gid, group_name=name, unread=unread_map(),
        owner_unread=owner_unread_map(), msg=msg)


def on_rt_status(state):
    # 断线边沿检测：connected 从 True 变 False 才算断线，冻结本进程的游标推进。
    # connects 字段不能用作判据——它每个会话归零、每次心跳都 +1，不是断线计数。
    # 进程刚起、还没连上过（prev_connected 为 None）时不算，避免启动抖动误判。
    with _PUSH_CURSOR["lock"]:
        prev = _PUSH_CURSOR.get("prev_connected")
        now = bool(state.get("connected"))
        if prev is True and not now:
            _PUSH_CURSOR["dirty"] = True
            print("[push-cursor] 检测到推送断线，冻结本进程的游标推进", flush=True)
        _PUSH_CURSOR["prev_connected"] = now
    HUB.broadcast("status", realtime=state)


def ensure_realtime(restart=False):
    """按需启动推送线程；登录态变化时可 restart=True 重建。"""
    if login_expired():
        return None
    with _RT["lock"]:
        old = _RT["rt"]
        if old is not None and not restart:
            return old
        if old is not None:
            old.stop()
            _RT["rt"] = None
        if not auth.local_status():
            return None
        try:
            from realtime import Realtime
            from weibo_api import WeiboClient
            client = WeiboClient(verbose=False, min_interval=0)
            rt = Realtime(client, on_event=on_push, on_status=on_rt_status,
                          on_login_expired=notify_login_expired)
            rt.start()
        except Exception as e:
            print(f"[realtime] 启动失败：{type(e).__name__}: {e}", flush=True)
            return None
        _RT["client"] = client
        _RT["rt"] = rt
        return rt


def realtime_status():
    rt = _RT["rt"]
    return rt.status() if rt else {"running": False, "connected": False, "error": "未启动"}


# ---------- 发送群消息 ----------

_SEND_LOCK = threading.Lock()


def _api_client():
    client = _RT["client"]
    if client is None:
        client = WeiboClient(verbose=False, min_interval=0)
        _RT["client"] = client
    return client


# ---------- 链接预览卡片 ----------
# 只有「整条消息就是一个链接」时前端才来要预览。支持六站：
# 微博（t.cn 展开 + 登录态 statuses/show 取作者/正文/配图）、
# B站（b23.tv 展开 + OG 标签）、微信公众号（OG 标签 + 作者兜底）、
# GitHub（仓库页 OG 标签，去掉模板化的「Contribute to ...」尾巴）、
# 网易云音乐（歌曲/歌单页 OG 标签，去掉营销尾巴）、
# 新浪新闻（news.sina.cn / k.sina.cn 文章页 OG 标签，过滤默认占位图与站点通用 OG）。
# 其它外链不做卡片，直接返回失败让前端保持原链接，避免任意抓站拖慢界面。
# 结果存 meta 表，成功缓存 7 天、失败缓存 1 小时，避免反复抓同一条。
_LP_PREFIX = "linkprev8:"   # v8：新增新浪新闻链接预览（v7 及以前缓存不再命中）
_LP_TTL_OK = 7 * 24 * 3600
_LP_TTL_BAD = 3600
_LP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")


def _lp_key(url):
    return _LP_PREFIX + hashlib.md5(url.encode("utf-8")).hexdigest()


def _lp_load(url):
    conn = get_conn()
    try:
        raw = get_meta(conn, _lp_key(url))
    finally:
        conn.close()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _lp_save(url, payload):
    conn = get_conn()
    try:
        set_meta(conn, _lp_key(url), json.dumps(payload, ensure_ascii=False))
    finally:
        conn.close()


def _lp_bid(url):
    """微博长链 → bid；不是微博链接返回 None。"""
    if not url:
        return None
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if not (host.endswith("weibo.com") or host.endswith("weibo.cn")):
            return None
        seg = [s for s in p.path.split("/") if s]
        if not seg:
            return None
        # m.weibo.cn/detail/BID、weibo.com/uid/BID 两种都覆盖
        if seg[0] in ("detail", "status", "comment") and len(seg) > 1:
            return seg[1]
        return seg[-1]
    except Exception:
        return None


def _lp_auth_failed(r):
    """判断依赖微博登录态的 OG 请求是否被服务端判鉴权失败。

    只认明确的 401/403、被导到 passport 登录页、或错误体里含 auth/login 字样；
    网络超时、5xx、第三方站点失败一律不算，避免误弹扫码。
    """
    if r.status_code in (401, 403):
        return True
    final = (getattr(r, "url", "") or "").lower()
    if "passport.weibo.com" in final or "login.weibo.com" in final:
        return True
    try:
        body = r.text[:800].lower()
    except Exception:
        return False
    return ("auth failed" in body or "auth fail" in body
            or "cookie expires" in body or "login required" in body)


def _lp_weibo(bid):
    r = _api_client().s.get("https://weibo.com/ajax/statuses/show?id=" + bid,
                            headers={"User-Agent": _LP_UA}, timeout=15)
    if _lp_auth_failed(r):
        raise LoginRequired("微博链接预览鉴权失败")
    d = r.json()
    user = d.get("user") or {}
    title = (user.get("screen_name") or "").strip()
    # 摘要保留 [思考] 这类表情占位符原样（带方括号，让人看得出是表情），
    # 前端按纯文本显示、不渲染成图片；只清掉零宽空格并压平换行与多余空白。
    desc = (d.get("text_raw") or "").replace("\u200b", "").replace("\ufeff", "")
    desc = re.sub(r"\s+", " ", desc).strip()[:90]
    image = ""
    for v in (d.get("pic_infos") or {}).values():
        if not isinstance(v, dict):
            continue
        image = ((v.get("thumbnail") or {}).get("url")
                 or (v.get("bmiddle") or {}).get("url")
                 or v.get("original_pic") or v.get("bmiddle_pic")
                 or v.get("thumbnail_pic") or "")
        if image:
            break
    uid = user.get("id") or ""
    return {"title": title, "desc": desc, "image": image,
            "url": f"https://weibo.com/{uid}/{bid}", "kind": "weibo"}


def _lp_meta(doc, *names):
    """逐个 <meta> 标签解析属性，避免跨标签 .*? 在大页面上灾难性回溯。"""
    found = {}
    for m in re.finditer(r"<meta\b[^>]*>", doc[:200000], re.I):
        tag = m.group(0)
        k = re.search(r"\b(?:property|name)\s*=\s*([\"'])(.*?)\1", tag, re.I)
        if not k:
            continue
        v = re.search(r"\bcontent\s*=\s*([\"'])(.*?)\1", tag, re.I | re.S)
        if v:
            found[k.group(2).strip().lower()] = html_mod.unescape(v.group(2)).strip()
    for n in names:
        val = found.get(n.lower())
        if val:
            return val
    return ""


def _lp_og(url, referer="", limit=600000):
    """抓网页 OG / Twitter Card 标签。流式读取并限量，避免微信文章动辄数 MB 拖慢界面。"""
    import requests
    headers = {"User-Agent": _LP_UA}
    if referer:
        headers["Referer"] = referer
    with requests.get(url, headers=headers, timeout=(8, 12),
                      allow_redirects=True, stream=True) as r:
        chunks, total = [], 0
        for chunk in r.iter_content(65536):
            chunks.append(chunk)
            total += len(chunk)
            if total >= limit:
                break
        final_url = r.url or url
        enc = r.encoding or "utf-8"
    if enc.lower() == "iso-8859-1":
        enc = "utf-8"
    try:
        doc = b"".join(chunks).decode(enc, "ignore")
    except LookupError:
        doc = b"".join(chunks).decode("utf-8", "ignore")
    title = _lp_meta(doc, "og:title", "twitter:title")
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", doc, re.I | re.S)
        title = html_mod.unescape(m.group(1)).strip() if m else ""
    desc = _lp_meta(doc, "og:description", "twitter:description", "description")
    desc = re.sub(r"\s+", " ", html_mod.unescape(desc)).strip()[:120]
    image = _lp_meta(doc, "og:image", "twitter:image")
    if image and not image.startswith(("http://", "https://")):
        image = urljoin(final_url, image)
    author = _lp_meta(doc, "og:article:author")
    return {"title": title, "desc": desc, "image": image, "author": author,
            "url": final_url, "kind": "og"}


def _lp_bilibili(url):
    """B站视频/专栏页：OG 标签齐全（标题、简介、封面），封面在 hdslb.com 需带 Referer。"""
    data = _lp_og(url, referer="https://www.bilibili.com/")
    title = re.sub(r"[_｜|]?\s*哔哩哔哩_bilibili\s*$", "", data["title"]).strip()
    return {"title": title, "desc": data["desc"][:90], "image": data["image"],
            "url": data["url"], "kind": "bilibili"}


def _lp_wechat(url):
    """微信公众号文章：og:title / og:image 有，og:description 常为空，退回 og:article:author。"""
    data = _lp_og(url, referer="https://mp.weixin.qq.com/")
    desc = data["desc"] or ("作者：" + data["author"] if data["author"] else "")
    return {"title": data["title"], "desc": desc[:90], "image": data["image"],
            "url": data["url"], "kind": "wechat"}


def _lp_github(url):
    """GitHub 仓库页：OG 标题形如「GitHub - owner/repo: 描述」，摘要带模板尾巴，都清理掉。"""
    data = _lp_og(url, referer="https://github.com/")
    title = re.sub(r"^GitHub\s*-\s*", "", data["title"]).strip()
    desc = re.sub(r"\s*\.?\s*Contribute to .*? development by creating an account on GitHub\.?\s*$",
                  "", data["desc"]).strip()
    return {"title": title, "desc": desc[:90], "image": data["image"],
            "url": data["url"], "kind": "github"}


def _lp_netease(url):
    """网易云音乐歌曲/歌单页：y.music.163.com 的标题摘要带营销尾巴，music.163.com 更干净。

    hash 路由（music.163.com/#/song?id=...）和部分页面服务端只返回站点通用 OG，
    这种没有具体内容的卡片不如降级成纯链接。
    """
    data = _lp_og(url, referer="https://music.163.com/")
    if data["title"] == "网易云音乐" and data["desc"].startswith("网易云音乐是一款"):
        raise ValueError("generic netease og")
    title = re.sub(r"\s*-\s*(?:单曲|专辑|歌单|歌手|MV)\s*-\s*网易云音乐\s*$", "", data["title"]).strip()
    title = re.sub(r"\s*-\s*网易云音乐\s*$", "", title).strip()
    desc = re.sub(r"，(?:《[^》]*》下载|[^，]*下载).*$", "", data["desc"]).strip()
    image = data["image"].replace("http://", "https://", 1) if data["image"] else ""
    return {"title": title, "desc": desc[:90], "image": image,
            "url": data["url"], "kind": "netease"}


def _lp_sina_news(url):
    """新浪新闻文章页（news.sina.cn / k.sina.cn 等）：OG 标题、摘要、封面齐全。

    部分文章的 og:image 是站点通用 320X320 占位图，过滤掉以免卡片出现灰 logo；
    首页/频道页的站点通用 OG 没有具体内容，降级成纯链接。
    """
    data = _lp_og(url, referer="https://news.sina.cn/")
    title = re.sub(r"[_｜|]\s*新浪(?:新闻|网)(?:_手机新浪网)?\s*$", "", data["title"]).strip()
    desc = data["desc"][:90]
    if ("新浪新闻_手机新浪网" in data["title"]
            or desc.startswith(("手机新浪网新闻中心", "新浪网新闻中心"))):
        raise ValueError("generic sina news og")
    image = data["image"]
    if "/default/" in image or "320X320.png" in image:
        image = ""
    return {"title": title, "desc": desc, "image": image,
            "url": data["url"], "kind": "sina_news"}


def _lp_expand(url):
    """短链 → 长链：t.cn（微博）、b23.tv（B站）。不展开就没法判断归属、也拿不到 bid。

    微博匿名访问会被导到 passport.weibo.com/visitor/visitor?...&url=<真实长链>，
    所以既用登录态客户端跟随跳转，也从 visitor 的 url 参数里把真链抠出来。
    """
    if re.match(r"^https?://t\.cn/", url, re.I):
        try:
            r = _api_client().s.get(url, headers={"User-Agent": _LP_UA}, timeout=12,
                                    allow_redirects=True, stream=True)
            final = r.url or url
            code = r.status_code
            r.close()
            if code in (401, 403):
                raise LoginRequired("t.cn 短链展开鉴权失败")
            if "passport.weibo.com/visitor" in final:
                qs = parse_qs(urlparse(final).query)
                real = (qs.get("url") or qs.get("u") or [""])[0]
                if real:
                    return real
            if "passport.weibo.com" in final or "login.weibo.com" in final:
                raise LoginRequired("t.cn 短链被导向登录页")
            return final
        except LoginRequired:
            raise
        except Exception:
            return url
    if re.match(r"^https?://b23\.tv/", url, re.I):
        import requests
        try:
            r = requests.get(url, headers={"User-Agent": _LP_UA}, timeout=(8, 12),
                             allow_redirects=True, stream=True)
            final = r.url or url
            r.close()
            return final
        except Exception:
            return url
    return url


def _lp_fetch(url):
    cached = _lp_load(url)
    now = time.time()
    if cached and now - cached.get("ts", 0) < cached.get("ttl", _LP_TTL_OK):
        data = cached["data"] if cached.get("ok") else None
        # 早期版本把「抓到空页面」当成成功缓存了，这种记录忽略掉重新抓
        if data and (data.get("title") or data.get("desc") or data.get("image")):
            return data
    try:
        expanded = _lp_expand(url)
        host = (urlparse(expanded).hostname or "").lower()
        if host.endswith("weibo.com") or host.endswith("weibo.cn"):
            bid = _lp_bid(expanded)
            if not bid:
                raise ValueError("no weibo bid")
            data = _lp_weibo(bid)
        elif host == "mp.weixin.qq.com":
            data = _lp_wechat(expanded)
        elif host == "bilibili.com" or host.endswith(".bilibili.com"):
            data = _lp_bilibili(expanded)
        elif host in ("github.com", "www.github.com"):
            data = _lp_github(expanded)
        elif host in ("music.163.com", "y.music.163.com"):
            data = _lp_netease(expanded)
        elif host.endswith(".sina.cn"):
            data = _lp_sina_news(expanded)
        else:
            # 其它站点保持纯文本链接，避免任意外链抓取拖慢界面
            raise ValueError("unsupported link: " + host)
        if not (data.get("title") or data.get("desc") or data.get("image")):
            raise ValueError("empty preview")
        data["ok"] = True
        _lp_save(url, {"ts": now, "ttl": _LP_TTL_OK, "ok": True, "data": data})
        return data
    except LoginRequired as e:
        # 鉴权失败不写坏缓存，否则扫码恢复后仍会看到残缺卡片一小时
        notify_login_expired(str(e))
        return {"ok": False, "error": "login expired"}
    except Exception as e:
        _lp_save(url, {"ts": now, "ttl": _LP_TTL_BAD, "ok": False,
                       "error": str(e)[:120]})
        return {"ok": False, "error": "fetch failed"}


def link_preview_by_url(url):
    url = (url or "").strip()
    if not url.startswith(("http://", "https://", "www.")):
        return {"ok": False, "error": "invalid url"}
    if url.startswith("www."):
        url = "http://" + url
    return _lp_fetch(url)


def _lp_url_from_msg(content, extra_raw):
    """从消息行取用于预览的 URL：优先 extra.link.long/short，否则正文首个链接。

    与 link_preview() 原本的提取规则保持一致，抽出来给「首帧直出卡片」复用，
    保证下发时查的缓存键和前端 hydrate 请求时查的键是同一个。
    """
    try:
        extra = json.loads(extra_raw or "{}")
    except Exception:
        extra = {}
    link = extra.get("link") or {}
    url = (link.get("long") or link.get("short") or "").strip()
    if url:
        return url
    m = re.search(r"https?://[^\s<>\"'，。！？；：、（）【】《》「」\u3400-\u9fff]+",
                  content or "")
    return m.group(0) if m else ""


def attach_link_previews(msgs):
    """给消息列表里的纯链接消息就地附上已缓存的预览（字段 link_prev）。

    只读本地 meta 缓存、不发任何抓取；未命中或已过期的保持原样，
    由前端 hydrateLinkCards 兜底（那里才会触发抓取）。
    一次批量查询 meta，避免每条消息开一次连接。
    """
    now = time.time()
    urls = [_lp_url_from_msg(m.get("content"), m.get("extra"))
            if isinstance(m, dict) else "" for m in msgs]
    key_by_idx = {i: _lp_key(u) for i, u in enumerate(urls) if u}
    if not key_by_idx:
        return msgs
    uniq = tuple(set(key_by_idx.values()))
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT key,value FROM meta WHERE key IN (%s)"
            % ",".join("?" * len(uniq)), uniq).fetchall()
        raw = {r["key"]: r["value"] for r in rows}
    finally:
        conn.close()
    for i, key in key_by_idx.items():
        v = raw.get(key)
        if not v:
            continue
        try:
            cached = json.loads(v)
        except Exception:
            continue
        if not cached.get("ok") or now - cached.get("ts", 0) >= cached.get("ttl", _LP_TTL_OK):
            continue
        data = cached.get("data") or {}
        if data.get("title") or data.get("desc") or data.get("image"):
            msgs[i]["link_prev"] = data
    return msgs


def attach_img_ratios(msgs):
    """给图片消息就地附上缓存里的真实高宽比（字段 img_ratio，高/宽）。

    前端拿它预置占位框尺寸，图片加载前后气泡大小不变（不跳动）。
    只读本地 media 表；还没加载过的图没有该字段，前端用默认占位。
    """
    pairs = []
    for m in msgs:
        if isinstance(m, dict) and m.get("media_type") == 1 and m.get("fids"):
            f = _first_fid(m["fids"])
            if f:
                pairs.append((m, f))
    if not pairs:
        return msgs
    uniq = list(set(f for _, f in pairs))
    rmap = {}
    conn = get_conn()
    try:
        # 分批查，避免一页消息太多时触到 SQLite 的绑定参数上限
        for i in range(0, len(uniq), 400):
            chunk = uniq[i:i + 400]
            rows = conn.execute(
                "SELECT fid, ratio FROM media WHERE fid IN (%s)"
                % ",".join("?" * len(chunk)), chunk).fetchall()
            for r in rows:
                if r["ratio"]:
                    rmap[str(r["fid"])] = r["ratio"]
    finally:
        conn.close()
    for m, f in pairs:
        r = rmap.get(f)
        if r:
            m["img_ratio"] = r
    return msgs


def link_preview(gid, mid):
    conn = get_conn()
    try:
        row = get_message(conn, gid, mid)
    finally:
        conn.close()
    if not row:
        return {"ok": False, "error": "not found"}
    row = dict(row)
    url = _lp_url_from_msg(row.get("content"), row.get("extra"))
    if not url:
        return {"ok": False, "error": "no link"}
    out = link_preview_by_url(url)
    out["url"] = out.get("url") or url
    return out


def _self_uid():
    rt = _RT["rt"]
    if rt is not None and rt.uid:
        return str(rt.uid)
    try:
        from realtime import self_uid
        return self_uid(_api_client().s.cookies)
    except Exception:
        return None


def set_clipboard_text(text: str) -> bool:
    """把文本写进系统剪贴板（Windows）。

    为什么走服务端而不是浏览器 API：WebView2 里 navigator.clipboard 要权限、
    document.execCommand('copy') 要用户激活，两条路都可能被静默拒掉（实测在
    无头/受限环境里 execCommand 直接不返回）。本地进程是同一个用户，直接写
    剪贴板最稳。跟「链接交给 /api/open_url 打开」是同一个思路。
    """
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32

    # 64 位下句柄是指针：不声明 restype 会被截成 int，GlobalLock 直接拿到脏地址
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k32.GlobalFree.argtypes = [ctypes.c_void_p]
    u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]

    text = (text or "").replace("\x00", "")
    buf = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(buf)          # 含结尾 NUL
    if not u32.OpenClipboard(None):
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(GMEM_MOVEABLE, size)
        if not h:
            return False
        p = k32.GlobalLock(h)
        if not p:
            k32.GlobalFree(h)
            return False
        ctypes.memmove(p, buf, size)
        k32.GlobalUnlock(h)
        if not u32.SetClipboardData(CF_UNICODETEXT, h):
            k32.GlobalFree(h)          # 失败时句柄还归我们
            return False
        return True                    # 成功后内存归系统，不能自己 Free
    finally:
        u32.CloseClipboard()


def set_clipboard_image(path) -> bool:
    """把图片写进系统剪贴板（Windows，CF_DIB）。右键「复制图片」用。

    与 set_clipboard_text 同理走本地进程；用 Pillow 解码转成 BMP 再去掉
    BITMAPFILEHEADER（剪贴板只认 DIB）。没装 Pillow / 非 Windows 返回 False，
    前端会退回 Canvas + navigator.clipboard 兜底。
    """
    if os.name != "nt":
        return False
    try:
        import io
        from PIL import Image
    except Exception:
        return False
    try:
        im = Image.open(path)
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])   # 透明底铺白，避免剪贴板里发黑
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "BMP")
        dib = buf.getvalue()[14:]
    except Exception:
        return False
    if not dib:
        return False
    import ctypes
    from ctypes import wintypes

    CF_DIB = 8
    GMEM_MOVEABLE = 0x0002
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k32.GlobalFree.argtypes = [ctypes.c_void_p]
    u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    if not u32.OpenClipboard(None):
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
        if not h:
            return False
        p = k32.GlobalLock(h)
        if not p:
            k32.GlobalFree(h)
            return False
        ctypes.memmove(p, dib, len(dib))
        k32.GlobalUnlock(h)
        if not u32.SetClipboardData(CF_DIB, h):
            k32.GlobalFree(h)
            return False
        return True
    finally:
        u32.CloseClipboard()


def _persist_sent(gid, kind, name, resp, fid=None):
    """发送成功后的收尾：解析服务端回传的消息 → 入库 → 广播。

    文字和图片共用。图片要额外传 fid：**群聊发消息的响应里根本没有 fids**
    （只有 media_type=1 和 content=分享图片），不带下去就会出现「自己发的图
    先显示成 [图片] 分享图片，重启后才变成图」——因为重启时历史同步才把
    fids 补进库。fid 我们上传时明明拿到了，直接补进这条消息即可。
    """
    if kind == "user":
        from sync import parse_dm_message
        r = parse_dm_message(gid, resp or {})
    else:
        from sync import parse_message
        r = parse_message(gid, resp or {})
    if not r:
        # 保险起见不本地造 id，等推送帧回来入库
        return {"ok": True, "message": None}
    if fid and not r.get("fids"):
        r["fids"] = json.dumps([str(fid)])

    conn = get_conn()
    try:
        added = upsert_message(conn, gid, r["mid"], r["sender"], r["content"],
                               r["time_str"], r["ts"], r["uid"], r["extra"],
                               type=r["type"], media_type=r["media_type"],
                               sub_type=r["sub_type"], recall=r["recall"],
                               ref_mid=r["ref_mid"], fids=r["fids"],
                               media_url=r.get("media_url"), cover_fid=r.get("cover_fid"))
        if added:
            if r["uid"]:
                upsert_user(conn, r["uid"], screen_name=r["screen_name"], commit=False)
                if kind != "user":
                    upsert_members(conn, gid, [{"uid": r["uid"]}], commit=False)
            touch_group_last(conn, gid, r["mid"], r["ts"], r["content"], commit=False,
                             system=is_system_row(r.get("recall"), r.get("type"), r.get("uid"),
                                                  r.get("extra")))
        conn.commit()
    finally:
        conn.close()

    msg = {"id": 0, "group_id": gid, "msg_key": r["mid"], "sender": r["sender"],
           "sender_id": r["uid"], "display_name": r["sender"], "content": r["content"],
           "time_str": r["time_str"], "sort_ts": r["ts"], "extra": r["extra"],
           "type": r["type"], "media_type": r["media_type"], "recall": r["recall"],
           # 发图时必须带上，否则自己发的那张会被前端当成「[图片]」文字占位
           "fids": r["fids"], "media_url": r.get("media_url"),
           "cover_fid": r.get("cover_fid")}
    # 发了图就一定要广播：推送帧可能比这条回执先到（那时已入库、added=False），
    # 界面里先画成了文字占位，得靠这次带 fid 的广播把它换成图
    if added or (fid and r["fids"]):
        HUB.broadcast("message", group_id=gid, group_name=name,
                      unread=unread_map(), owner_unread=owner_unread_map(), msg=msg)
    return {"ok": True, "message": msg}


def _group_meta(gid):
    conn = get_conn()
    try:
        row = conn.execute("SELECT name, kind FROM groups WHERE group_id=?",
                           (gid,)).fetchone()
    finally:
        conn.close()
    kind = (row["kind"] if row else "group") or "group"
    return kind, (row["name"] if row else "")


def send_message(gid, content):
    """发一条消息：群聊 / 单聊自动分流，调接口 → 立刻入库并广播
    （推送回来时靠 msg_key 去重）。"""
    gid = str(gid or "").strip()
    content = (content or "").strip()
    if not gid:
        raise ValueError("缺少会话 id")
    if not content:
        raise ValueError("内容不能为空")
    if not auth.local_status():
        raise LoginRequired("登录态已失效，请重新扫码登录")

    kind, name = _group_meta(gid)
    with _SEND_LOCK:
        if kind == "user":
            resp = _api_client().send_direct_message(gid, content)
        else:
            resp = _api_client().send_group_message(gid, content)
    return _persist_sent(gid, kind, name, resp)


MAX_IMAGE_BYTES = 12 * 1024 * 1024


def send_image(gid, filename, data):
    """发一张图片：先上传拿 fid，再按 media_type=1 发消息。

    群聊 / 单聊共用上传接口，差别只有两处（都是抓包确认的）：
      - init 的 extprops.uploadType：群聊 3、单聊 1
      - 发消息：群聊 groupchat/send_message.json，单聊 direct_messages/new.json
    """
    gid = str(gid or "").strip()
    if not gid:
        raise ValueError("缺少会话 id")
    if not data:
        raise ValueError("图片是空的")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"图片太大（{len(data) / 1048576:.1f}MB，最多 12MB）")
    if not auth.local_status():
        raise LoginRequired("登录态已失效，请重新扫码登录")

    kind, name = _group_meta(gid)
    is_dm = kind == "user"

    with _SEND_LOCK:
        client = _api_client()
        fid = client.upload_image(gid, filename, data, upload_type=1 if is_dm else 3)
        resp = (client.send_direct_image(gid, fid) if is_dm
                else client.send_group_image(gid, fid))
    print(f"[send_image] {'dm' if is_dm else 'group'} {gid} fid={fid} bytes={len(data)} "
          f"-> {json.dumps(resp, ensure_ascii=False)[:160]}", flush=True)
    out = _persist_sent(gid, kind, name, resp, fid=fid)
    out["fid"] = fid
    return out


def recall_message(gid, mid):
    """撤回自己发的消息（群聊 / 单聊走不同接口）。成功后本地的「撤回」标记靠
    实时推送补上，界面里先就地给原消息画删除线做即时反馈。"""
    gid, mid = str(gid or "").strip(), str(mid or "").strip()
    if not gid or not mid:
        raise ValueError("缺少会话 id 或消息 mid")
    if not auth.local_status():
        raise LoginRequired("登录态已失效，请重新扫码登录")
    conn = get_conn()
    try:
        row = conn.execute("SELECT kind FROM groups WHERE group_id=?", (gid,)).fetchone()
    finally:
        conn.close()
    kind = (row["kind"] if row else "group") or "group"
    with _SEND_LOCK:
        if kind == "user":
            resp = _api_client().recall_direct_message(mid)
        else:
            resp = _api_client().recall_group_message(gid, mid)
    print(f"[recall] {kind} {gid} / {mid} -> {json.dumps(resp, ensure_ascii=False)[:200]}",
          flush=True)
    return {"ok": True, "resp": resp}



# ---------- 扫码登录（纯 HTTP，二维码直接显示在界面里） ----------

_login_lock = threading.Lock()
_login = {"q": None}


def login_start():
    """生成一张新的登录二维码，返回图片地址。"""
    try:
        q = qrlogin.QrLogin()
        info = q.start()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    with _login_lock:
        _login["q"] = q
    return {"image": info["image"]}


def login_poll():
    """轮询扫码状态；成功后验证接口并加密落盘凭证（cookies.dat）。"""
    with _login_lock:
        q = _login["q"]
    if q is None:
        return {"status": "idle"}
    try:
        st = q.poll()
    except Exception as e:
        return {"status": "error", "msg": f"{type(e).__name__}: {e}"}
    if st.get("status") != "ok":
        return st

    cs = st.get("cookies") or []
    try:
        from weibo_api import WeiboClient
        client = WeiboClient(cookies=cs, min_interval=0)
        contacts = (client.contacts() or {}).get("contacts") or []
    except Exception as e:
        return {"status": "error", "msg": f"接口验证失败：{e}"}
    if not contacts:
        return {"status": "error", "msg": "扫码成功但接口没返回会话，请重试"}

    auth.save_cookies(cs)
    reset_login_expired()
    with _login_lock:
        _login["q"] = None
    print(f"[login] 扫码登录成功：{len(cs)} 条 cookie，{len(contacts)} 个会话", flush=True)
    ensure_realtime(restart=True)
    # 扫码登录后无条件拉一次增量：重新登录往往发生在 cookie 失效、消息停更之后，
    # 库里通常已有历史消息。以前只在「库为空」时才同步，老用户重新登录后被跳过，
    # 于是推送连上了、新消息却没补下来，看起来像没同步成功。
    if SYNC.start():
        print("[sync] 扫码登录成功，自动开始增量同步", flush=True)
    return {"status": "ok", "groups": len(contacts)}


# ---------- 登出 / 清理 ----------

def _stop_realtime():
    """停掉实时推送线程，并丢掉它持有的登录态客户端。"""
    global _media_client_obj
    with _RT["lock"]:
        rt = _RT["rt"]
        _RT["rt"] = None
        _RT["client"] = None
    if rt is not None:
        try:
            rt.stop()
        except Exception:
            pass
    with _media_lock:
        _media_client_obj = None


# ---------- 自动更新：下载包 + 启动独立更新器 ----------
# 下载是后台线程跑，前端轮询 /api/update/status 看进度；下载完成后由前端调
# pywebview 的 quit_for_update() 让主程序退出，更新器等 PID 退出后覆盖文件。
_UPDATE = {"state": "idle", "pct": 0, "msg": ""}
_UPDATE_LOCK = threading.Lock()
_ALLOWED_DOWNLOAD_HOSTS = {
    "github.com", "objects.githubusercontent.com",
    "release-assets.githubusercontent.com", "github-releases.githubusercontent.com",
}


def update_status():
    with _UPDATE_LOCK:
        return dict(_UPDATE)


def _update_set(**kw):
    with _UPDATE_LOCK:
        _UPDATE.update(kw)


def _download_update(url, total_hint=None):
    """下载 GitHub Release 的 .zip 到 temp/update_pkg.zip，返回 (ok, path, error)。"""
    p = urlparse(url)
    if p.scheme != "https" or p.netloc.lower() not in _ALLOWED_DOWNLOAD_HOSTS:
        return False, None, "更新包地址不合法"
    tmp = app_root() / "temp"
    tmp.mkdir(parents=True, exist_ok=True)
    dest = tmp / "update_pkg.zip"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": f"{update_check.REPO_NAME}/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0) or total_hint or 0
            got = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if total:
                    _update_set(pct=min(99, int(got * 100 / total)))
        if not zipfile.is_zipfile(dest):
            return False, None, "下载的文件不是有效的 zip 更新包"
        return True, dest, None
    except Exception as e:
        try:
            dest.unlink(missing_ok=True)
        except Exception:
            pass
        return False, None, f"{type(e).__name__}: {e}"


def start_update(url, total_hint=None):
    """返回 (是否启动, 错误)。真正下载在后台线程，进度查 update_status()。"""
    with _UPDATE_LOCK:
        if _UPDATE["state"] == "downloading":
            return False, "已有更新正在进行"
    _update_set(state="downloading", pct=0, msg="正在下载更新包…")

    def worker():
        ok, path, err = _download_update(url, total_hint)
        if not ok:
            _update_set(state="error", msg="下载失败", pct=0)
            # 错误细节点单独存一份，前端可选择展示
            with _UPDATE_LOCK:
                _UPDATE["error"] = err
            return
        app_dir = app_root()
        log = app_dir / "temp" / "updater.log"
        if getattr(sys, "frozen", False):
            updater = app_dir / "internal" / "updater.exe"
            cmd = [str(updater)]
        else:
            # 源码运行：用当前解释器跑 updater.py
            cmd = [sys.executable, str(ROOT / "updater.py")]
        args = ["--pid", str(os.getpid()), "--zip", str(path),
                "--app", str(app_dir), "--log", str(log)]
        try:
            kwargs = {"close_fds": True}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            subprocess.Popen(cmd + args, **kwargs)
            _update_set(state="ready", pct=100, msg="更新包已下载，准备重启…")
        except Exception as e:
            with _UPDATE_LOCK:
                _UPDATE["state"] = "error"
                _UPDATE["msg"] = "启动更新器失败"
                _UPDATE["error"] = str(e)

    threading.Thread(target=worker, daemon=True).start()
    return True, None


def ui_rev():
    """磁盘上 index.html 的指纹（sha1 前 8 位 + 修改时间）+ 软件版本信息。

    设置面板底部会显示这行。界面排版类改动「改了没生效」时，先比这个 rev：
    如果面板上显示的 rev 和当前文件的 rev 不一致，说明窗口里跑的是旧页面
    （最常见的原因是旧窗口没关，启动脚本发现 8765 被占用就直接退出了）。

    版本号 / 软件名一并返回，前端的页面 title 和设置里的版本行据此动态填入，
    不再写死在 index.html —— 版本号只在 version.py 里改一处即可。
    """
    f = VIEWER_DIR / "index.html"
    try:
        raw = f.read_bytes()
    except OSError:
        return {"rev": None, "mtime": None, "size": None,
                "app_name": APP_NAME, "version": APP_VERSION}
    return {
        "rev": hashlib.sha1(raw).hexdigest()[:8],
        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f.stat().st_mtime)),
        "size": len(raw),
        "app_name": APP_NAME,
        "version": APP_VERSION,
    }


_VERSION_HEADING = re.compile(r'^v(\d+\.\d+\.\d+|x\.x\.x)\b')


def changelog_section(version):
    """取 changelog.txt 里与 version 对应的那一段正文（去掉标题行和分隔线）。

    version 形如 '1.2.1'；匹配 changelog 里的 'v1.2.1 ...' 标题，
    读到下一个版本标题为止。找不到就返回空串，前端会给出提示。
    """
    f = resource_dir() / "changelog.txt"
    try:
        text = f.read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        m = _VERSION_HEADING.match(line.strip())
        if m and m.group(1) == version:
            start = i + 1
            break
    if start is None:
        return ""
    out = []
    for line in lines[start:]:
        stripped = line.strip()
        if _VERSION_HEADING.match(stripped):
            break
        # 跳过标题正下方的分隔线（------）
        if not out and stripped and set(stripped) == {"-"}:
            continue
        out.append(line.rstrip())
    # 去掉段首/段尾空行
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


# —— 跨「Python 侧 / 页面侧」共享的界面偏好 ——
# 目前只有一条：点窗口右上角叉号的行为。
#   close 直接退出
#   tray  最小化到托盘
#   None  还没选过 —— 第一次点叉时弹一次窗问用户，选完立刻存下来，以后不再问
# 设置面板里只有 close / tray 两个单选；还没选过时两个都不勾，并提示「第一次点叉会问你」。
# 历史值 ask（每次询问）读出来同样算「没选过」，正好让老用户补选一次。
# 为什么存库而不是 localStorage：点叉的时候是 Python 在 FormClosing 里同步决策的，
# 那一瞬间去 evaluate_js 读页面变量会和 UI 线程互锁，只能读本进程就能拿到的数据。
CLOSE_ACTIONS = ("close", "tray")


def get_close_action():
    """读「关闭按钮」偏好：'close' / 'tray' / None（还没选过）。库异常时当没选过。"""
    try:
        v = get_meta(get_conn(), "close_action", "")
    except Exception:
        return None
    return v if v in CLOSE_ACTIONS else None


def set_close_action(value):
    if value not in CLOSE_ACTIONS:
        raise ValueError(f"close_action 只能是 {' / '.join(CLOSE_ACTIONS)}")
    set_meta(get_conn(), "close_action", value)
    return value


# ---------- 新消息托盘闪烁开关 ----------
# 存在库里而不是 tray 对象上：右键菜单与启动时读的是同一份偏好。
# 缺失/异常都当「开启」——这是新功能默认行为，别因为老库没这个 key 就静默关掉。
def get_tray_flash():
    try:
        v = get_meta(get_conn(), "tray_flash", "1")
    except Exception:
        return True
    return str(v) != "0"


def set_tray_flash(enabled):
    set_meta(get_conn(), "tray_flash", "1" if enabled else "0")
    return bool(enabled)


# ---------- 用户名显示方式 ----------
# 'both'（群昵称(微博昵称)，默认）/ 'group'（群昵称）/ 'weibo'（微博昵称）。
def get_name_mode_pref():
    return get_name_mode(get_conn())


def set_name_mode_pref(mode):
    if mode not in NAME_MODES:
        raise ValueError(f"name_mode 只能是 {' / '.join(NAME_MODES)}")
    return set_name_mode(get_conn(), mode)


def _wipe_local_data():
    """删除全部本地用户数据：聊天库、图片/文件缓存、浏览器 profile。

    不动 `data/webview`：那是当前窗口正在用的 WebView2 缓存，且只含本地
    127.0.0.1 页面的东西，没有微博凭证。
    返回 (removed, failed)。
    """
    removed, failed = [], []
    targets = [Path(str(DB_PATH) + s) for s in ("", "-wal", "-shm")]
    targets += [data_dir() / "media", data_dir() / "file", ROOT / "user_data",
                data_dir() / "ai_config.dat"]
    for p in targets:
        try:
            if p.is_dir():
                shutil.rmtree(p)
            elif p.exists():
                p.unlink()
            else:
                continue
            removed.append(p.name)
        except OSError as e:
            failed.append({"name": p.name, "error": e.strerror or str(e)})
    return removed, failed


def do_logout(wipe=False):
    """退出登录：停后台任务 + 删登录凭证；wipe=True 时连本地数据一起删。

    凭证删除后本机不再有可用的会话票据，重新使用必须扫码登录。
    """
    SYNC.cancel()
    stopped = SYNC.wait_stopped(10)
    _stop_realtime()
    reset_login_expired()
    cleared = auth.clear_cookies()
    removed, failed = ([], [])
    if wipe:
        removed, failed = _wipe_local_data()
    HUB.broadcast("logout", wipe=wipe)
    print(f"[logout] 退出登录（wipe={wipe}）：凭证已清={cleared}，"
          f"删除 {len(removed)} 项，失败 {len(failed)} 项，同步已停={stopped}", flush=True)
    return {"ok": True, "loggedOut": True, "credentialCleared": cleared,
            "syncStopped": stopped, "removed": removed, "failed": failed}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status, body: bytes, ctype="application/json; charset=utf-8",
              cache=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _ai_body(self):
        """AI 接口统一读请求体并校验来源；失败时已回错误响应，返回 None。"""
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not self._same_origin():
            self._json({"ok": False, "error": "非法来源"}, 403)
            return None
        try:
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

    def _same_origin(self):
        """校验请求来自本站页面，用于挡跨站表单/跨源 POST。

        本机服务没有鉴权，写操作至少不能让别的网页直接打进来。判定用
        「Origin 与本次请求的 Host 一致」而不是硬编码 8765：端口可配置
        （测试时会换端口），硬编码会导致正常请求被误判为非法来源。
        Origin 缺失（curl、非浏览器客户端）时放行——浏览器发跨站 POST
        必然会带 Origin，缺失的情况不构成本地网页被利用的路径。
        """
        origin = self.headers.get("Origin")
        if not origin:
            return True
        p = urlparse(origin)
        return p.scheme in ("http", "https") and p.netloc == (self.headers.get("Host") or "")

    def _open_url(self, url):
        """用系统默认浏览器打开消息里的链接。

        WebView 内 target=_blank 不可靠（可能被拦或无反应），前端统一把点击
        交给这里；只放行 http/https，避免被当成命令或其他协议打开。
        """
        u = (url or "").strip()
        p = urlparse(u)
        if p.scheme not in ("http", "https") or not p.netloc:
            self._json({"ok": False, "error": "only http(s) urls"}, 400)
            return
        try:
            webbrowser.open(u)
            self._json({"ok": True})
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)

    IMG_CTYPE = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                 "webp": "image/webp", "gif": "image/gif"}

    THUMB_HOSTS = ("sinaimg.cn", "hdslb.com", "mmbiz.qpic.cn", "qpic.cn",
                   "opengraph.githubassets.com", "music.126.net")

    @staticmethod
    def _thumb_referer(host):
        if host.endswith("hdslb.com"):
            return "https://www.bilibili.com/"
        if host.endswith(("mmbiz.qpic.cn", "qpic.cn")):
            return "https://mp.weixin.qq.com/"
        if host.endswith("opengraph.githubassets.com"):
            return "https://github.com/"
        if host.endswith("music.126.net"):
            return "https://music.163.com/"
        if host.endswith("sinaimg.cn"):
            return "https://news.sina.cn/"
        return media.UA_REFERER

    def _link_thumb(self, url):
        """链接预览卡片的封面图：后端下载缓存后返回本地文件。

        各站图片 CDN 有防盗链，WebView 从 127.0.0.1 页面请求直链会自动带本机
        referer 被拒，前端 onerror 只能降级成链接图标。这里复用直链图缓存
        （media.ensure_remote_url），由后端按站点补 Referer 下载，前端走本地地址；
        只允许微博 / B站 / 微信 / GitHub / 网易云 / 新浪新闻的图片域名。
        """
        url = (url or "").strip()
        host = (urlparse(url).hostname or "").lower()
        if (not url.startswith(("http://", "https://"))
                or not any(host.endswith(s) for s in self.THUMB_HOSTS)):
            self._json({"error": "invalid image url"}, 400)
            return
        key = "lp_" + hashlib.md5(url.encode("utf-8")).hexdigest()
        try:
            conn = get_conn()
            try:
                with _media_lock:
                    info = media.ensure_remote_url(
                        _media_client(), conn, url, key,
                        referer=self._thumb_referer(host))
            finally:
                conn.close()
            self._serve_file(Path(info["path"]),
                             self.IMG_CTYPE.get(info["ext"], "application/octet-stream"),
                             immutable=True)
        except Exception:
            # 图片取不到就 404，前端 onerror 降级成链接图标
            self._send(404, b"", "text/plain")

    def _media(self, fid, gid, mid=None, kind=None):
        """媒体按需下载并缓存，之后直接读文件（带长缓存头）。

        kind：
          - 缺省：图片（media_type 1）或动画表情（media_type 15）
          - orig：点开大图要的原图（msget 整张，缩略图会被微博裁掉两头）
          - cover：视频封面（media_type 10 的 video_pic_fid）
          - video：视频文件本体（msget 取 mp4，支持 Range 拖动进度）
        允许只给 (gid, mid)：老消息库里没存 fid/直链，向接口单条补一次并回写。
        """
        conn = get_conn()
        try:
            row = None
            if mid and gid:
                row = conn.execute(
                    "SELECT fids, media_url, cover_fid, media_type FROM messages "
                    "WHERE group_id=? AND msg_key=?", (gid, mid)).fetchone()
                if row and not (row["fids"] or row["media_url"] or row["cover_fid"]):
                    self._resolve_media(conn, gid, mid)
                    row = conn.execute(
                        "SELECT fids, media_url, cover_fid, media_type FROM messages "
                        "WHERE group_id=? AND msg_key=?", (gid, mid)).fetchone()
            mt = row["media_type"] if row else None

            # 视频文件：直接流式返回（不整块读进内存）
            if kind == "video":
                vfid = _first_fid(row["fids"]) if row else None
                vfid = vfid or (fid or "").strip() or None
                if not vfid or not str(vfid).isdigit():
                    self._json({"error": "no video fid"}, 404)
                    return
                with _media_lock:
                    info = media.ensure_msget(_media_client(), conn, vfid, gid=gid or None)
                self._serve_file(Path(info["path"]), "video/mp4")
                return

            # 视频封面
            if kind == "cover":
                cfid = (row["cover_fid"] if row else None) or (fid or "").strip() or None
                if not cfid or not str(cfid).isdigit():
                    self._json({"error": "no cover fid"}, 404)
                    return
                with _media_lock:
                    info = media.ensure_thumb(_media_client(), conn, cfid, gid=gid or None)
                self._serve_file(Path(info["path"]),
                                 self.IMG_CTYPE.get(info["ext"], "application/octet-stream"),
                                 immutable=False)
                return

            # 动画表情：直链图（wx*.sinaimg.cn），按 URL 末段做缓存键
            if mt == 15 or kind == "sticker":
                url = (row["media_url"] if row else None)
                if not url:
                    url = self._resolve_media(conn, gid, mid) if mid else None
                if not url:
                    self._json({"error": "no sticker url"}, 404)
                    return
                key = url.split("?")[0].rstrip("/").split("/")[-1] or str(mid)
                with _media_lock:
                    info = media.ensure_remote_url(_media_client(), conn, url, key)
                self._serve_file(Path(info["path"]),
                                 self.IMG_CTYPE.get(info["ext"], "application/octet-stream"),
                                 immutable=False)
                return

            # 点开大图要看的原图。气泡里是 600px 缩略图，微博会把超宽/超长图
            # 中心裁剪（1170×202 的横条缩成 600×250，两边直接没了），
            # 所以浮层单独取 msget 原图，缓存成 <fid>.orig.<ext>，不动缩略图那份。
            if kind == "orig":
                ofid = (_first_fid(row["fids"]) if row else None) or (fid or "").strip()
                if not ofid and mid:
                    ofid = self._resolve_media(conn, gid, mid)
                ofid = (ofid or "").strip()
                if not ofid or not ofid.isdigit():
                    self._json({"error": "no fid"}, 404)
                    return
                with _media_lock:
                    info = media.ensure_original(_media_client(), conn, ofid, gid=gid or None)
                self._serve_file(Path(info["path"]),
                                 self.IMG_CTYPE.get(info["ext"], "application/octet-stream"),
                                 immutable=False)
                return

            # 普通图片（含老消息补 fid）
            if not fid and row:
                fid = _first_fid(row["fids"])
            if not fid and mid:
                fid = self._resolve_media(conn, gid, mid)
            fid = (fid or "").strip()
            if not fid or not fid.isdigit():
                self._json({"error": "no fid"}, 404)
                return
            with _media_lock:
                info = media.ensure_thumb(_media_client(), conn, fid, gid=gid or None)
            self._serve_file(Path(info["path"]),
                             self.IMG_CTYPE.get(info["ext"], "application/octet-stream"),
                             immutable=False)
        except media.MediaError as e:
            self._json({"error": str(e)}, 404)
        except FileNotFoundError:
            self._json({"error": "file missing"}, 404)
        finally:
            conn.close()

    def _serve_file(self, path: Path, ctype: str, immutable: bool = True):
        """发送本地文件；客户端中途断开（关浮层/拖进度条/切群）是正常现象，
        静默结束这一条请求，不让 socket 异常冒泡到 socketserver 打一屏 traceback。
        FileNotFoundError 仍然抛给 _media，按原来的 404 处理。
        """
        try:
            return self._send_file(path, ctype, immutable)
        except FileNotFoundError:
            raise
        except OSError:
            self.close_connection = True
            return

    def _send_file(self, path: Path, ctype: str, immutable: bool = True):
        """发送本地文件；视频用 206 + Range 才能拖动进度条。

        图片不能发 immutable：URL 里只有 fid，同一张图重新下载后 URL 不变，
        `max-age=1y, immutable` 会让浏览器一直用旧的坏图（缩略图被裁那次就是这样）。
        给图片改成 ETag + no-cache —— 每次回来问一句，没变回 304（省流量），
        变了就拿到新内容。
        """
        size = path.stat().st_size
        etag = f'"{size}-{int(path.stat().st_mtime)}"'
        rng = self.headers.get("Range") or ""
        if not immutable and not rng and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        start, end, partial = 0, size - 1, False
        if rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].partition("-")
            try:
                if a:
                    start = int(a)
                if b:
                    end = int(b)
            except ValueError:
                start, end = 0, size - 1
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            partial = True
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("ETag", etag)
        self.send_header("Cache-Control",
                         "public, max-age=31536000, immutable" if immutable else "no-cache")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remain = length
            while remain > 0:
                chunk = f.read(min(256 * 1024, remain))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remain -= len(chunk)

    def _resolve_media(self, conn, gid, mid):
        """老消息没存 fid / 直链：单条查接口补上并回写；返回可用的 fid 或直链。"""
        try:
            r = _media_client().get(
                f"/webim/groupchat/query_message.json?mid={mid}&id={gid}"
                "&source=209678993")
            msg = (r or {}).get("message") or {}
        except Exception as e:
            print(f"[media] 补媒体信息失败 mid={mid}: {e}", flush=True)
            return None
        fids = msg.get("fids") or []
        media_url = None
        if msg.get("media_type") == 15:
            for pi in (msg.get("pic_infos") or []):
                u = pi.get("bmiddle_pic") or pi.get("original_pic") or pi.get("thumbnail_pic")
                if u:
                    media_url = u.replace("http://", "https://")
                    break
        cover = (msg.get("annotations") or {}).get("video_pic_fid")
        sets, vals = [], []
        if fids:
            sets.append("fids=?")
            vals.append(json.dumps(fids))
        if media_url:
            sets.append("media_url=?")
            vals.append(media_url)
        if cover:
            sets.append("cover_fid=?")
            vals.append(str(cover))
        try:
            if sets:
                conn.execute(f"UPDATE messages SET {', '.join(sets)} "
                             "WHERE group_id=? AND msg_key=?", vals + [gid, mid])
                conn.commit()
        except Exception as e:
            print(f"[media] 回写媒体信息失败 mid={mid}: {e}", flush=True)
        if media_url:
            return media_url
        return str(fids[0]) if fids else None

    def _image_source(self, conn, gid, mid):
        """图片（media_type 1）/ 动画表情（15）消息 → (本地原图路径, ext)。

        fid 缺失先单条向接口补；原图没缓存就走 msget 下载。找不到抛 MediaError。
        """
        row = conn.execute(
            "SELECT fids, media_type, media_url FROM messages "
            "WHERE group_id=? AND msg_key=?", (gid, mid)).fetchone()
        if not row:
            raise media.MediaError("消息不存在")
        if row["media_type"] == 15:
            url = row["media_url"] or self._resolve_media(conn, gid, mid)
            if not url:
                raise media.MediaError("无法获取表情图片")
            key = url.split("?")[0].rstrip("/").split("/")[-1] or str(mid)
            with _media_lock:
                info = media.ensure_remote_url(_media_client(), conn, url, key)
            return info["path"], (info.get("ext") or "gif")
        fid = _first_fid(row["fids"])
        if not fid:
            self._resolve_media(conn, gid, mid)
            row = conn.execute(
                "SELECT fids FROM messages WHERE group_id=? AND msg_key=?",
                (gid, mid)).fetchone()
            fid = _first_fid(row["fids"]) if row else None
        if not fid or not str(fid).isdigit():
            raise media.MediaError("无法获取图片（fid 缺失，可能太旧或已清理）")
        with _media_lock:
            info = media.ensure_original(_media_client(), conn, fid, gid=gid or None)
        return info["path"], info["ext"]

    def _save_image(self, gid, mid):
        """图片/表情消息：把原图保存到数据目录 file 文件夹（与文件消息同一处）。

        气泡右键「保存图片」和大图浮层「保存」共用；重名自动加 (1)、(2)。
        """
        gid, mid = str(gid or "").strip(), str(mid or "").strip()
        if not gid or not mid:
            self._json({"error": "缺少会话 id 或消息 mid"}, 400)
            return
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT time_str FROM messages WHERE group_id=? AND msg_key=?",
                (gid, mid)).fetchone()
            if not row:
                self._json({"error": "消息不存在"}, 404)
                return
            path, ext = self._image_source(conn, gid, mid)
            ext = (ext or "jpg").lower()
            stamp = re.sub(r"\D", "", row["time_str"] or "")[:14]
            base = f"图片_{stamp}" if len(stamp) >= 8 else f"图片_{mid}"
            from paths import data_dir
            downloads = data_dir() / "file"
            downloads.mkdir(parents=True, exist_ok=True)
            dest = downloads / f"{base}.{ext}"
            i = 1
            while dest.exists():
                dest = downloads / f"{base} ({i}).{ext}"
                i += 1
            shutil.copyfile(path, dest)
            self._json({"ok": True, "path": str(dest), "name": dest.name,
                        "size": dest.stat().st_size})
        except media.MediaError as e:
            self._json({"error": str(e)}, 404)
        except FileNotFoundError:
            self._json({"error": "缓存文件丢失"}, 404)
        finally:
            conn.close()

    def _copy_image(self, gid, mid):
        """图片/表情消息：把图片写进系统剪贴板（右键「复制图片」用）。"""
        gid, mid = str(gid or "").strip(), str(mid or "").strip()
        if not gid or not mid:
            self._json({"ok": False, "error": "缺少会话 id 或消息 mid"}, 400)
            return
        conn = get_conn()
        try:
            path, _ext = self._image_source(conn, gid, mid)
            ok = set_clipboard_image(path)
            self._json({"ok": bool(ok)} if ok else
                       {"ok": False, "error": "图片写入剪贴板失败"})
        except media.MediaError as e:
            self._json({"ok": False, "error": str(e)}, 404)
        except FileNotFoundError:
            self._json({"ok": False, "error": "缓存文件丢失"}, 404)
        finally:
            conn.close()

    def _save_file(self, gid, mid):
        """文件消息（media_type 5）：下载缓存后复制到数据目录 file 文件夹
        （与 media 同级，即 data/file/）。

        点击附件卡片时调用。fid 缺失（老消息/别人发的文件）先向接口单条
        查询补上；重名自动加 (1)、(2) 后缀，不覆盖已有文件。
        """
        gid, mid = str(gid or "").strip(), str(mid or "").strip()
        if not gid or not mid:
            self._json({"error": "缺少会话 id 或消息 mid"}, 400)
            return
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT content, fids FROM messages WHERE group_id=? AND msg_key=?",
                (gid, mid)).fetchone()
            if not row:
                self._json({"error": "消息不存在"}, 404)
                return
            fid = _first_fid(row["fids"])
            if not fid:
                # 老消息没存 fid：单条查接口补上再重读
                self._resolve_media(conn, gid, mid)
                row = conn.execute(
                    "SELECT content, fids FROM messages WHERE group_id=? AND msg_key=?",
                    (gid, mid)).fetchone()
                fid = _first_fid(row["fids"])
            if not fid or not str(fid).isdigit():
                self._json({"error": "无法获取文件（服务端 fid 缺失，"
                                     "该消息可能太旧或已被清理）"}, 404)
                return
            with _media_lock:
                info = media.ensure_msget(_media_client(), conn, fid, gid=gid or None)
            # 原文件名存的就是消息 content（如「微博聊天v261127.7z」）
            name = (row["content"] or "").strip() or f"文件.{info['ext']}"
            name = re.sub(r'[\\/:*?"<>|\r\n]', "_", name).strip() or "文件"
            # 若本地缓存扩展名更有信息量且原文件名没有扩展名，补上
            if "." not in name and info.get("ext") and info["ext"] != "bin":
                name += "." + info["ext"]
            # 保存到数据目录 file 文件夹（与 media 同级，随数据走）
            from paths import data_dir
            downloads = data_dir() / "file"
            downloads.mkdir(parents=True, exist_ok=True)
            dest = downloads / name
            stem, suffix = dest.stem, dest.suffix
            i = 1
            while dest.exists():
                dest = downloads / f"{stem} ({i}){suffix}"
                i += 1
            shutil.copyfile(info["path"], dest)
            self._json({"ok": True, "path": str(dest), "name": name,
                        "size": dest.stat().st_size})
        except media.MediaError as e:
            self._json({"error": str(e)}, 404)
        except FileNotFoundError:
            self._json({"error": "缓存文件丢失"}, 404)
        finally:
            conn.close()

    def _open_folder(self, gid, mid):
        """在系统文件管理器（Windows 资源管理器）里打开 data/file/ 文件夹，
        若该消息保存过文件则顺带选中它。

        文件卡片右键「打开文件夹」调用。文件名由消息 content 按 _save_file
        同样的清洗规则算出，再在 file/ 目录里匹配（含 (1)(2) 重名后缀）；
        找不到具体文件（还没保存过）就只打开文件夹本身。
        """
        gid, mid = str(gid or "").strip(), str(mid or "").strip()
        from paths import data_dir
        folder = data_dir() / "file"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            target = None
            if gid and mid:
                conn = get_conn()
                try:
                    row = conn.execute(
                        "SELECT content FROM messages WHERE group_id=? AND msg_key=?",
                        (gid, mid)).fetchone()
                finally:
                    conn.close()
                if row:
                    name = re.sub(r'[\\/:*?"<>|\r\n]', "_",
                                  (row["content"] or "").strip()).strip()
                    if name:
                        # 精确名优先，其次匹配「名 (1).ext」这类重名后缀
                        direct = folder / name
                        if direct.exists():
                            target = direct
                        else:
                            stem, suffix = direct.stem, direct.suffix
                            pat = re.compile(r"^" + re.escape(stem) + r" \(\d+\)"
                                             + re.escape(suffix) + r"$")
                            for p in folder.iterdir():
                                if p.is_file() and pat.match(p.name):
                                    target = p
                                    break
            if target is not None:
                # /select, 让资源管理器打开目录并高亮选中该文件
                subprocess.Popen(["explorer", "/select,", str(target)])
                self._json({"ok": True, "path": str(target), "selected": True})
            else:
                subprocess.Popen(["explorer", str(folder)])
                self._json({"ok": True, "path": str(folder), "selected": False})
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def _sse(self, obj):
        line = "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"
        self.wfile.write(line.encode("utf-8"))
        self.wfile.flush()

    def _stream(self):
        """SSE：新消息由服务端直接推给界面。"""
        ensure_realtime()
        q = HUB.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self._sse({"kind": "hello", "unread": unread_map(),
                       "owner_unread": owner_unread_map(),
                       "realtime": realtime_status()})
            while True:
                try:
                    item = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self._sse(item)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            HUB.unsubscribe(q)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/stream":
            self._stream()
            return
        if path == "/api/media":
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            self._media(one("fid"), one("gid"), one("mid"), one("kind"))
            return
        if path == "/api/link_thumb":
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            self._link_thumb(one("url", ""))
            return
        if path == "/api/save_file":
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            self._save_file(one("gid"), one("mid"))
            return
        if path == "/api/save_image":
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            self._save_image(one("gid"), one("mid"))
            return
        if path == "/api/clipboard_image":
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            self._copy_image(one("gid"), one("mid"))
            return
        if path == "/api/open_folder":
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            self._open_folder(one("gid"), one("mid"))
            return
        if path.startswith("/api/"):
            conn = get_conn()
            qs = parse_qs(parsed.query)
            one = lambda k, d=None: (qs.get(k, [d])[0] if qs.get(k) else d)
            try:
                if path == "/api/auth":
                    ok = auth.local_status()
                    uid = None
                    if ok:
                        try:
                            uid = _self_uid()
                        except Exception:
                            uid = None
                    self._json({"logged_in": ok, "uid": uid})
                elif path == "/api/realtime":
                    self._json(realtime_status())
                elif path == "/api/login/qr":
                    self._json(login_start())
                elif path == "/api/login/poll":
                    self._json(login_poll())
                elif path == "/api/sync/status":
                    self._json(SYNC.status())
                elif path == "/api/groups":
                    rows = [dict(r) for r in list_groups(conn)]
                    me = _self_uid()
                    umap = unread_counts(conn, me)
                    omap = owner_unread_counts(conn, me)
                    # 预览同样现算：从消息表取最近一条非系统提示消息，
                    # 不信任 last_preview 快照（历史遗留的系统提示/旧消息就清掉了）
                    pmap = preview_map(conn)
                    for r in rows:
                        # 未读由本地 read_mid 游标现算，不用 groups.unread 旧列
                        r["unread"] = umap.get(r["group_id"], 0)
                        r["owner_unread"] = omap.get(r["group_id"], 0)
                        r["last_preview"] = pmap.get(r["group_id"], "")
                    self._json(rows)
                elif path == "/api/pins":
                    self._json({"pins": pins_list(conn)})
                elif path == "/api/ui_rev":
                    # 当前磁盘上这份前端的「指纹」：设置面板底部会显示出来。
                    # 排查「改了 CSS 但界面没变」时，先看这行 rev 对不对得上——
                    # 对不上就是窗口还开着旧页面（或者 WebView 缓存了旧的 index.html）。
                    self._json(ui_rev())
                elif path == "/api/changelog":
                    # 版本信息弹窗用：读 changelog.txt 里当前版本那一段更新内容。
                    self._json({"version": APP_VERSION,
                                "notes": changelog_section(APP_VERSION)})
                elif path == "/api/update/check":
                    self._json(update_check.check_for_update(
                        APP_VERSION, force=one("force") == "1", conn=conn))
                elif path == "/api/update/status":
                    self._json(update_status())
                elif path == "/api/prefs":
                    # 设置面板要显示「点叉的行为」和「用户名显示方式」；桌面端 Python 在关窗时也读前者
                    self._json({"close_action": get_close_action(),
                                "name_mode": get_name_mode_pref()})
                elif path == "/api/owner_alert":
                    self._json({"off": owner_alert_off(conn)})
                elif path == "/api/folded":
                    self._json({"folded": folded_list(conn)})
                elif path == "/api/ai/config":
                    self._json(ai_agent.public_config())
                elif path == "/api/ai/history":
                    self._json({"sessions": ai_agent.get_history()})
                elif path == "/api/ai/estimate":
                    try:
                        days = min(90, max(1, int(one("days") or 30)))
                    except ValueError:
                        days = 30
                    self._json(ai_tools.scope_preview(
                        conn, ai_agent.load_config(), one("group_id"), days=days))
                elif path == "/api/calendar/counts":
                    # 日历按天发言热度：排除系统提示，日期范围与搜索口径一致
                    self._json({"days": daily_message_counts(
                        conn,
                        group_id=one("group_id") or None,
                        date_from=one("from") or None,
                        date_to=one("to") or None)})
                elif path == "/api/messages/count":
                    # 未读条数：游标之后还剩多少条。定位视图只载入锚点前后各一段，
                    # 中间到真正最新之间是空的，前端数不出来，只能问库。
                    self._json({"count": count_messages(
                        conn,
                        one("group_id", ""),
                        keyword=one("keyword"),
                        after_mid=one("after_mid"),
                        before_mid=one("before_mid"),
                        include_recall=one("include_recall", "1") != "0",
                    )})
                elif path == "/api/messages":
                    around = one("around_mid")
                    if around:
                        # 引用跳转：取目标消息前后各一半，整体替换当前视图
                        rows = messages_around(conn, one("group_id", ""), around,
                                               limit=int(one("limit", 500)))
                    else:
                        # after_mid 是向下翻页游标：默认正序，取紧跟游标之后的一页；
                        # before_mid / 普通列表默认倒序（打开群先看到最新）
                        after = one("after_mid")
                        if after:
                            order_desc = one("order", "") == "desc"
                        else:
                            order_desc = one("order", "desc") != "asc"
                        rows = query_messages(
                            conn,
                            group_id=one("group_id", ""),
                            keyword=one("keyword"),
                            sender=one("sender"),
                            sender_id=one("sender_id"),
                            date_from=one("date_from"),
                            date_to=one("date_to"),
                            limit=int(one("limit", 500)),
                            offset=int(one("offset", 0)),
                            before_mid=one("before_mid"),
                            after_mid=after,
                            include_recall=one("include_recall", "1") != "0",
                            order_desc=order_desc,
                        )
                    # 引用一律由前端按文本解析（网页端/移动端同一套规则），
                    # 这里不再做「按正文反查原消息」的回溯还原。
                    out = [dict(r) for r in rows]
                    # 纯链接消息带上已缓存的预览：前端首帧直接渲染成卡片，
                    # 不再经历「先文字→异步替换」那一下肉眼可见的变化。
                    attach_link_previews(out)
                    attach_img_ratios(out)
                    gid = one("group_id", "")
                    if gid:
                        rev = revoked_mids(conn, gid)
                        for m in out:
                            m["revoked"] = 1 if str(m["msg_key"]) in rev else 0
                        # 打开会话（普通浏览）时后台对账最近撤回：主路径已由实时
                        # 331 帧秒级划线，这里只兜底 331 丢帧/当时离线的情况——
                        # 重拉历史发现服务端已改写的 344 后补广播 recall。
                        if (not one("around_mid") and not one("keyword")
                                and not one("sender") and not one("sender_id")):
                            reconcile_recalls(gid)
                    self._json(out)
                elif path == "/api/message":
                    # 按 mid 取单条，供「引用跳转」用
                    row = get_message(conn, one("group_id", ""), one("mid", ""))
                    self._json(dict(row) if row else {"error": "not found"}, 200)
                elif path == "/api/quote_target":
                    # 引用跳转：按归一化文本在全群消息里定位被引用的原消息
                    hit = quote_target(conn, one("gid", "") or one("group_id", ""),
                                       one("text", ""), anchor_mid=one("mid"),
                                       body=one("body"))
                    self._json({"mid": hit})
                elif path == "/api/senders":
                    # 粉丝群官方机器人（防诈公告/标识播报等）不是真人，不进昵称筛选名单
                    rows = [dict(r) for r in list_senders(conn, one("group_id", ""))
                            if str(r["uid"]) != "5394206608"]
                    self._json(rows)
                elif path == "/api/open_url":
                    # 消息里的链接 → 系统默认浏览器
                    self._open_url(one("url", ""))
                elif path == "/api/link_preview":
                    # 纯链接消息 → 预览卡片（微博走内部接口，其余抓 OG）
                    mid = one("mid", "")
                    if mid:
                        self._json(link_preview(one("group_id", "") or one("gid", ""), mid))
                    else:
                        self._json(link_preview_by_url(one("url", "")))
                else:
                    self._json({"error": "not found"}, 404)
            finally:
                conn.close()
            return

        # 静态文件
        if path in ("/", "/index.html"):
            f = VIEWER_DIR / "index.html"
        else:
            f = (VIEWER_DIR / path.lstrip("/")).resolve()
            if not str(f).startswith(str(VIEWER_DIR.resolve())) or not f.exists():
                self._json({"error": "not found"}, 404)
                return
        ctype = {"html": "text/html; charset=utf-8",
                 "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                 "svg": "image/svg+xml"}.get(f.suffix.lstrip(".").lower(),
                                             "text/plain; charset=utf-8")
        # 明确禁止缓存：这几份是本地文件，改完就想立刻生效。
        # 以前不发任何缓存头，WebView2 会按启发式规则留住旧 index.html，
        # 于是「改了 CSS 重启还是老样子」——这类排查浪费过好几次时间。
        self._send(200, f.read_bytes(), ctype, cache="no-store, must-revalidate")

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/ai/history":
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            ai_agent.clear_history()
            self._json({"ok": True})
            return
        m = re.fullmatch(r"/api/ai/history/([A-Za-z0-9_-]+)", parsed.path)
        if m:
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            ai_agent.delete_history(m.group(1))
            self._json({"ok": True})
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/ai/"):
            body = self._ai_body()
            if body is None:
                return
            p = parsed.path
            if p == "/api/ai/config":
                ai_agent.merge_key(body)
                self._json({"ok": True, "config": ai_agent.public_config()})
            elif p == "/api/ai/thinking":
                # 设置页编辑服务商/地址/模型时实时查询该组合支持的思考档位
                cfg = {**ai_agent.load_config(),
                       "base_url": str(body.get("base_url") or ""),
                       "model": str(body.get("model") or ""),
                       "thinking_level": str(body.get("thinking_level") or "off")}
                self._json({"ok": True, "thinking": ai_llm.thinking_capability(
                    ai_llm.normalize_config(cfg))})
            elif p == "/api/ai/test":
                ok, msg = ai_agent.test_config(body)
                self._json({"ok": ok, "message": msg})
            elif p == "/api/ai/stop":
                self._json({"ok": ai_agent.stop_run(str(body.get("run_id") or ""))})
            elif p == "/api/ai/history/clear":
                ai_agent.clear_history()
                self._json({"ok": True})
            elif p == "/api/ai/ask":
                run_id, cancel = ai_agent.start_run()
                self._sse_start()
                if not run_id:
                    # 已有未收尾的 run：直接拒绝，避免后台叠加请求打满 RPM
                    err = {"code": "BUSY",
                           "message": "已有分析任务正在运行或收尾，请稍候再试（避免请求叠加触发限流）"}
                    self.wfile.write(
                        (f"event: error\ndata: {json.dumps(err, ensure_ascii=False)}\n\n").encode("utf-8"))
                    self.wfile.flush()
                    return
                conn = get_conn()
                try:
                    for ev in ai_agent.ask(conn, body.get("question"),
                                           body.get("group_id"), run_id, cancel,
                                           selected_date=body.get("date"),
                                           local_count=body.get("local_count")):
                        line = (f"event: {ev['event']}\ndata: "
                                f"{json.dumps(ev['data'], ensure_ascii=False)}\n\n")
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    cancel.set()
                    ai_agent.end_run(run_id)
                finally:
                    conn.close()
            else:
                self._json({"ok": False, "error": "not found"}, 404)
            return
        if parsed.path == "/api/update/start":
            # 触发更新：下载 zip + 启动独立更新器。 destructive，校验来源与 content-type。
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""   # 先读完请求体，避免连接被重置
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ctype:
                self._json({"ok": False, "error": "Content-Type 必须是 application/json"}, 415)
                return
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            url = str(body.get("asset_url") or "")
            if not url:
                self._json({"ok": False, "error": "缺少更新包地址"}, 400)
                return
            ok, err = start_update(url, body.get("asset_size"))
            if not ok:
                self._json({"ok": False, "error": err}, 409)
                return
            self._json({"ok": True})
            return
        if parsed.path in ("/api/logout", "/api/logout/wipe"):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""   # 先读完请求体，避免连接被重置
            # 本机服务没有鉴权，破坏性操作至少挡掉跨站表单/跨源请求
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ctype:
                self._json({"ok": False, "error": "Content-Type 必须是 application/json"}, 415)
                return
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            wipe = parsed.path.endswith("/wipe")
            # 删数据不可逆，要求前端显式带确认标记，避免误触发
            if wipe and body.get("confirm") != "wipe":
                self._json({"ok": False, "error": "缺少确认标记 confirm=wipe"}, 400)
                return
            try:
                self._json(do_logout(wipe=wipe))
            except Exception as e:
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
            return
        if parsed.path == "/api/read":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                gid = str((json.loads(raw) or {}).get("group_id") or "")
            except Exception:
                gid = ""
            if gid:
                mark_read(gid)
            self._json({"ok": True, "unread": unread_map()})
            return
        if parsed.path == "/api/prefs":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) or {}
            except Exception:
                body = {}
            result = {"ok": True}
            try:
                # 两份偏好可单独提交：设置面板里「关闭按钮」和「用户名显示方式」
                # 分别保存，只提交其中一项时另一项不校验、不改动。
                if "close_action" in body:
                    action = str(body.get("close_action") or "")
                    if action not in CLOSE_ACTIONS:
                        self._json({"ok": False,
                                    "error": f"close_action 只能是 {' / '.join(CLOSE_ACTIONS)}"}, 400)
                        return
                    result["close_action"] = set_close_action(action)
                if "name_mode" in body:
                    mode = str(body.get("name_mode") or "")
                    if mode not in NAME_MODES:
                        self._json({"ok": False,
                                    "error": f"name_mode 只能是 {' / '.join(NAME_MODES)}"}, 400)
                        return
                    result["name_mode"] = set_name_mode_pref(mode)
                self._json(result)
            except Exception as e:
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
            return
        if parsed.path == "/api/clipboard":
            # 右键「复制」：由本地进程写系统剪贴板（浏览器 API 在 WebView2 里不可靠）
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                text = str((json.loads(raw) or {}).get("text") or "")
            except Exception:
                text = ""
            if not text.strip():
                self._json({"ok": False, "error": "内容为空"}, 400)
                return
            try:
                ok = set_clipboard_text(text[:200000])
            except Exception as e:
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
                return
            self._json({"ok": bool(ok)})
            return
        if parsed.path == "/api/send":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""   # 先把请求体读完，避免连接被重置
            # 本机服务没有鉴权，至少挡掉跨站表单/跨源请求
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ctype:
                self._json({"ok": False, "error": "Content-Type 必须是 application/json"}, 415)
                return
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            gid = body.get("group_id") or body.get("gid") or ""
            content = body.get("content") or ""
            try:
                self._json(send_message(gid, content))
            except LoginRequired as e:
                notify_login_expired(str(e))
                self._json({"ok": False, "login": False,
                            "error": f"登录态已失效：{e}"}, 401)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 502)
            return
        if parsed.path == "/api/send_image":
            # 图片直接以原始字节 POST（前端同一个源，不必绕 multipart）：
            #   /api/send_image?group_id=xxx&name=xxx.png   body=图片字节
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_IMAGE_BYTES:
                self.rfile.read(min(n, 1 << 20))
                self._json({"ok": False, "error": "图片太大（最多 12MB）"}, 413)
                return
            raw = self.rfile.read(n) if n else b""
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            qs = parse_qs(parsed.query)
            one = lambda k, d="": (qs.get(k, [d])[0] if qs.get(k) else d)
            fname = one("name") or "image.png"
            try:
                self._json(send_image(one("group_id"), fname, raw))
            except LoginRequired as e:
                notify_login_expired(str(e))
                self._json({"ok": False, "login": False,
                            "error": f"登录态已失效：{e}"}, 401)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 502)
            return
        if parsed.path == "/api/recall":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ctype:
                self._json({"ok": False, "error": "Content-Type 必须是 application/json"}, 415)
                return
            if not self._same_origin():
                self._json({"ok": False, "error": "非法来源"}, 403)
                return
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            try:
                self._json(recall_message(body.get("group_id") or body.get("gid"),
                                          body.get("mid")))
            except LoginRequired as e:
                notify_login_expired(str(e))
                self._json({"ok": False, "login": False,
                            "error": f"登录态已失效：{e}"}, 401)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)}, 400)
            except Exception as e:
                self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 502)
            return
        if parsed.path == "/api/quote_names":
            # 无名引用层（移动端长引用）批量反查被引用者显示名（只读，无副作用）
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            gid = str(body.get("gid") or body.get("group_id") or "")
            items = body.get("items") or []
            if isinstance(items, dict):
                items = list(items.values())
            items = [it for it in items[:200]
                     if isinstance(it, dict) and it.get("mid")]
            if gid and items:
                conn = get_conn()
                try:
                    names = quote_author_names(conn, gid, items)
                finally:
                    conn.close()
            else:
                names = [None] * len(items)
            self._json({"names": names})
            return
        if parsed.path == "/api/pin":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            print(f"[pin] body={body}", flush=True)
            pins = set_pin(body.get("group_id"), bool(body.get("pinned")))
            print(f"[pin] result={pins}", flush=True)
            self._json({"ok": True, "pins": pins})
            return
        if parsed.path == "/api/owner_alert":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            off = set_owner_alert(body.get("group_id"), bool(body.get("enabled")))
            self._json({"ok": True, "off": off})
            return
        if parsed.path == "/api/folded":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            folded = set_folded(body.get("group_id"), bool(body.get("folded")))
            self._json({"ok": True, "folded": folded})
            return
        if parsed.path == "/api/sync/stop":
            cancelled = SYNC.cancel()
            self._json({"cancelled": cancelled, "status": SYNC.status()})
            return
        if parsed.path == "/api/sync":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            targets = None
            if raw:
                try:
                    targets = (json.loads(raw) or {}).get("groups")
                except Exception:
                    targets = None
            started = SYNC.start(targets)
            self._json({"started": started, "status": SYNC.status()})
            return
        self._json({"error": "not found"}, 404)

    def log_message(self, *args):  # 静默访问日志
        pass


if __name__ == "__main__":
    if not DB_PATH.exists():
        get_conn()  # 初始化空库
    r = ui_rev()
    print(f"查看器已启动：http://localhost:{PORT}  界面 rev={r['rev']} ({r['mtime']})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
