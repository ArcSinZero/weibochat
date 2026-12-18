"""微博 webim 接口直连客户端 —— 完全不需要浏览器。

用法：
    from weibo_api import WeiboClient, LoginRequired
    c = WeiboClient()                       # 默认用加密凭证 cookies.dat
    data = c.get("/webim/2/direct_messages/contacts.json?...")

设计要点：
- 凭证经 auth 模块读写：DPAPI 加密的 cookies.dat（见 secure_store.py），
  也兼容 Playwright 导出的明文格式与简化的 name/value 格式
- 响应里若有 Set-Cookie 刷新，会自动回写凭证，延长登录态寿命
- 遇到鉴权失败抛 LoginRequired，上层提示重新登录
- 内置请求节流，避免高频触发风控
"""

import hashlib
import json
import mimetypes
import sys
import time
import uuid
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
import auth  # noqa: E402

BASE = "https://api.weibo.com"
SOURCE = "209678993"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# 和网页版 Chrome 131 的客户端提示头保持一致
SEC_CH_UA = '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'


class LoginRequired(RuntimeError):
    """登录态缺失或已失效。"""


class WeiboClient:
    def __init__(self, cookie_file=None, cookies=None, min_interval=0.4, timeout=20,
                 verbose=False):
        # cookie_file 显式给出时按明文 JSON 文件读写（调试/导出用）；
        # 不传则走 auth 的加密凭证（cookies.dat）
        self.cookie_file = Path(cookie_file) if cookie_file else None
        self.timeout = timeout
        self.min_interval = min_interval
        self.verbose = verbose
        self._last_call = 0.0
        self._saved_state = None
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Referer": BASE + "/chat",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            # 实测网页版的 XHR 会带这三个客户端提示头，且同源 GET 不带 Origin
            "sec-ch-ua": SEC_CH_UA,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        })
        # cookies 传入时直接用（登录流程里验证用），否则读本地文件
        if cookies is not None:
            self._apply_cookies(cookies)
        else:
            self.load_cookies()

    # ---------- cookie ----------

    def load_cookies(self):
        if self.cookie_file is None:
            raw = auth.load_cookies()
            if not raw:
                raise LoginRequired("未登录或登录凭证已损坏，请在界面里点「扫码登录」")
            self._apply_cookies(raw)
            return
        if not self.cookie_file.exists():
            raise LoginRequired(
                f"找不到 {self.cookie_file.name}，请在界面里点「扫码登录」完成登录")
        try:
            raw = json.loads(self.cookie_file.read_text(encoding="utf-8"))
        except Exception as e:
            raise LoginRequired(f"cookie 文件无法解析：{e}")
        self._apply_cookies(raw)

    def _apply_cookies(self, raw):
        if isinstance(raw, dict):
            raw = [{"name": k, "value": v} for k, v in raw.items()]

        n = 0
        for c in raw:
            if not isinstance(c, dict) or "name" not in c:
                continue
            domain = c.get("domain") or c.get("host") or ".weibo.com"
            if not domain.startswith("."):
                domain = "." + domain
            if "weibo" not in domain and "sina" not in domain:
                continue
            try:
                self.s.cookies.set(c["name"], c.get("value", ""),
                                   domain=domain, path=c.get("path", "/"))
                n += 1
            except Exception:
                pass
        if not n:
            raise LoginRequired("没有可用的 weibo/sina 域 cookie，请重新登录")
        self._saved_state = self._state()

    def _state(self):
        return tuple(sorted((c.name, c.value) for c in self.s.cookies))

    def save_cookies(self, force=False):
        """把当前 session 的 cookie 写回凭证（仅在有变化时）。"""
        state = self._state()
        if not force and state == self._saved_state:
            return False
        data = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                for c in self.s.cookies]
        try:
            if self.cookie_file is None:
                auth.save_cookies(data)
            else:
                self.cookie_file.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            self._saved_state = state
            return True
        except Exception:
            return False

    def cookie_names(self):
        return {c.name for c in self.s.cookies}

    # ---------- 请求 ----------

    def _throttle(self):
        gap = time.time() - self._last_call
        if gap < self.min_interval:
            time.sleep(self.min_interval - gap)
        self._last_call = time.time()

    def get(self, path_and_query, retries=3):
        """GET 接口并返回解析后的 JSON；鉴权问题抛 LoginRequired。"""
        url = path_and_query if path_and_query.startswith("http") else BASE + path_and_query
        last_err = None

        for attempt in range(retries):
            self._throttle()
            try:
                r = self.s.get(url, timeout=self.timeout)
            except requests.RequestException as e:
                last_err = e
                if self.verbose:
                    print(f"    [net] {type(e).__name__}，第 {attempt + 1} 次重试", flush=True)
                time.sleep(1.2 * (attempt + 1))
                continue

            if r.status_code in (401, 403):
                raise LoginRequired(f"HTTP {r.status_code}，登录态已失效")
            if r.status_code >= 500:
                last_err = RuntimeError(f"HTTP {r.status_code}")
                time.sleep(1.8 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")

            try:
                data = r.json()
            except ValueError:
                head = r.text[:300]
                if "passport" in r.url or "登录" in head or "visitor" in head.lower():
                    raise LoginRequired("接口被重定向到登录页，登录态已失效")
                last_err = RuntimeError(f"非 JSON 响应: {head[:100]}")
                time.sleep(1.2)
                continue

            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, str) and ("auth" in err.lower() or "login" in err.lower()):
                raise LoginRequired(f"接口报错: {err}")

            self.save_cookies()
            return data

        raise RuntimeError(f"请求失败（已重试 {retries} 次）：{last_err}")

    def post_form(self, path, payload, retries=3):
        """表单 POST（网页版 axios 的默认编码方式）；鉴权问题抛 LoginRequired。"""
        url = path if path.startswith("http") else BASE + path
        last_err = None

        for attempt in range(retries):
            self._throttle()
            try:
                r = self.s.post(url, data=payload, timeout=self.timeout,
                                headers={"Origin": BASE,
                                         "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})
            except requests.RequestException as e:
                last_err = e
                if self.verbose:
                    print(f"    [net] {type(e).__name__}，第 {attempt + 1} 次重试", flush=True)
                time.sleep(1.2 * (attempt + 1))
                continue

            if r.status_code in (401, 403):
                raise LoginRequired(f"HTTP {r.status_code}，登录态已失效")
            if r.status_code >= 500:
                last_err = RuntimeError(f"HTTP {r.status_code}")
                time.sleep(1.8 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")

            try:
                data = r.json()
            except ValueError:
                raise RuntimeError(f"非 JSON 响应: {r.text[:120]}")

            # 微博的业务错误也是 HTTP 200，需要看 error_code
            if isinstance(data, dict) and data.get("error_code"):
                raise RuntimeError(f"{data.get('error') or '发送失败'} "
                                   f"(error_code {data['error_code']})")

            self.save_cookies()
            return data

        raise RuntimeError(f"请求失败（已重试 {retries} 次）：{last_err}")

    # ---------- 便捷方法 ----------

    def contacts(self):
        return self.get(
            f"/webim/2/direct_messages/contacts.json?special_source=3&add_virtual_user=3,4"
            f"&is_show_admin=1&source={SOURCE}&t={int(time.time() * 1000)}")

    def send_group_message(self, gid, content):
        """发一条群文字消息。注意：不能带 fids 参数（空串也会报 21297）。"""
        content = (content or "").strip()
        if not content:
            raise ValueError("内容不能为空")
        if len(content) > 2000:
            raise ValueError("内容太长（最多 2000 字）")
        return self.post_form("/webim/groupchat/send_message.json", {
            "id": str(gid),
            "content": content,
            "media_type": "0",
            "annotations": '{"webchat":1}',
            "is_encoded": "0",
            "source": SOURCE,
            "t": str(int(time.time() * 1000)),
        })

    # ---------- 图片 ----------

    def upload_image(self, gid, filename, data, upload_type=3):
        """上传一张聊天图片，返回 fid。

        网页版实测是两步（2026-11 抓包）：
          1. /webim/fileplatform/init.json  —— 带 md5/长度/文件名，换 fileToken 与分片大小
          2. /webim/uploadx.json?is_chunk=1 —— 分片 POST（小图一块），最后一块的响应带 fid
        init 里的 type 固定 dm_attachment_pic，recipientId 就是会话 id；
        extprops 的 uploadType 群聊是 3、单聊是 1（抓包确认，填错能传上去但发不出去）。
        """
        data = data or b""
        if not data:
            raise ValueError("图片是空的")
        name = (filename or "image.png").replace("\\", "/").split("/")[-1][:80] or "image.png"
        md5 = hashlib.md5(data).hexdigest()
        init = self.post_form("/webim/fileplatform/init.json", {
            "extprops": json.dumps({"uploadType": int(upload_type),
                                    "recipientId": str(gid)},
                                   separators=(",", ":")),
            "length": str(len(data)),
            "name": name,
            "type": "dm_attachment_pic",
            "md5": md5,
            "check": md5,
            "source": SOURCE,
        })
        token = (init or {}).get("fileToken")
        if not token:
            raise RuntimeError(
                f"上传初始化失败：{json.dumps(init, ensure_ascii=False)[:120]}")
        # init 返回的 length 是分片大小，单位 KB（实测 1024 = 1MB）。
        # 网页版：<1MB 一块发完（chunks=1），大图按 1MB 切，最后一块的响应才带 fid。
        kb = int((init or {}).get("length") or 0)
        size = kb * 1024 if kb >= 64 else len(data)
        size = max(1, min(size, max(1, len(data))))
        total = max(1, (len(data) + size - 1) // size)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        url = f"{BASE}/webim/uploadx.json?source={SOURCE}&is_chunk=1"
        fid = None
        for i in range(total):
            form = {
                "name": name,
                "chunk": str(i),
                "chunks": str(total),
                "source": SOURCE,
                "filelength": "",
                "filecheck": "",
                "filetoken": token,
                "startloc": str(i * size),
                "selectId": str(gid),
                "percent": "",
            }
            files = {"file": (name, data[i * size:(i + 1) * size], mime)}
            r = self.s.post(url, data=form, files=files, timeout=90,
                            headers={"Origin": BASE, "Referer": BASE + "/chat"})
            if r.status_code in (401, 403):
                raise LoginRequired(f"HTTP {r.status_code}，登录态已失效")
            if r.status_code != 200:
                raise RuntimeError(f"上传失败 HTTP {r.status_code}: {r.text[:120]}")
            try:
                resp = r.json()
            except ValueError:
                raise RuntimeError(f"上传返回不是 JSON: {r.text[:120]}")
            if isinstance(resp, dict) and resp.get("error_code"):
                raise RuntimeError(f"上传失败：{resp.get('error')} "
                                   f"(error_code {resp['error_code']})")
            fid = (resp or {}).get("fid") or fid
        if not fid:
            raise RuntimeError("上传完成但没有拿到 fid")
        self.save_cookies()
        return str(fid)

    def send_group_image(self, gid, fid):
        """把已上传的 fid 作为图片消息发到群里。

        与文字消息同一个接口，区别是 media_type=1、content 固定「分享图片」、
        带上 fids；return_detail=1 让服务端把整条消息回传，便于立刻入库。
        """
        return self.post_form("/webim/groupchat/send_message.json", {
            "id": str(gid),
            "content": "分享图片",
            "media_type": "1",
            "fids": str(fid),
            "return_detail": "1",
            "annotations": json.dumps({"webchat": 1, "clientid": uuid.uuid4().hex[:19]},
                                      separators=(",", ":")),
            "source": SOURCE,
        })

    def send_direct_image(self, uid, fid):
        """把已上传的 fid 作为图片消息发给某个用户。

        抓包结果（2026-12）：仍是 /webim/2/direct_messages/new.json，
        字段 text 固定「分享图片」、带 fids 与 media_type=1，
        但不要 is_encoded / decodetime / t（私聊文字才带）。
        """
        clientid = uuid.uuid4().hex[:29]
        return self.post_form("/webim/2/direct_messages/new.json", {
            "uid": str(uid),
            "fids": str(fid),
            "text": "分享图片",
            "media_type": "1",
            "extensions": json.dumps({"clientid": clientid}, separators=(",", ":")),
            "source": SOURCE,
        })

    def send_direct_message(self, uid, content):
        """给某个用户（或官方账号）发一条私聊文字消息。

        网页版同一个接口 /webim/2/direct_messages/new.json，
        表单字段：text / uid / is_encoded / decodetime / extensions(clientid)。
        """
        content = (content or "").strip()
        if not content:
            raise ValueError("内容不能为空")
        if len(content) > 2000:
            raise ValueError("内容太长（最多 2000 字）")
        clientid = uuid.uuid4().hex[:19]
        return self.post_form("/webim/2/direct_messages/new.json", {
            "uid": str(uid),
            "text": content,
            "is_encoded": "0",
            "decodetime": "1",
            "extensions": json.dumps({"clientid": clientid}, separators=(",", ":")),
            "source": SOURCE,
            "t": str(int(time.time() * 1000)),
        })

    def recall_group_message(self, gid, mid):
        """撤回一条自己发的群消息（网页版同款接口，仅限发出后 3 分钟内）。

        网页版 axios 请求体就是 gid + mid（拦截器补 source），超时服务端返回
        「recall msg not allowed, over 3 mins!」。
        """
        return self.post_form("/webim/groupchat/recall.json", {
            "gid": str(gid),
            "mid": str(mid),
            "source": SOURCE,
        })

    def recall_direct_message(self, mid):
        """撤回自己发的私聊消息（同样限 3 分钟内）。

        实测参数只有 id（消息 mid）：传 uid 会报「miss required parameter(id)」。
        """
        return self.post_form("/webim/2/direct_messages/recall.json",
                              {"id": str(mid), "source": SOURCE})

    def check_login(self):
        """以会话列表能否拿到数据作为登录判定。"""
        try:
            contacts = (self.contacts() or {}).get("contacts") or []
            return len(contacts) > 0
        except LoginRequired:
            return False
        except Exception:
            return False


if __name__ == "__main__":
    c = WeiboClient(verbose=True)
    print("cookie 条目:", len(list(c.s.cookies)), "| 关键:", sorted(
        n for n in c.cookie_names() if n in ("SUB", "SUBP", "SCF", "ALF")))
    data = c.contacts()
    contacts = data.get("contacts") or []
    print(f"会话数: {len(contacts)}")
    for x in contacts[:3]:
        u = x.get("user") or {}
        print(f"  {u.get('name')} id={u.get('id')}")
