"""微博扫码登录 —— 纯 HTTP 实现，不依赖浏览器/WebView。

为什么走这条路：
  WebView2 会把 Cookies 数据库独占锁住，运行期间任何程序都读不到；
  pywebview 的 get_cookies() 在这个版本返回空列表，
  于是「界面里扫码 → 拿 cookie」没办法可靠完成。
  而微博扫码登录本来就是一组 HTTP 接口，直接用 requests 走完，
  二维码显示在我们自己的界面里，体验反而更干净。

流程：
  1. qrcode/image  拿 qrid + 二维码图片地址
  2. qrcode/check  轮询：50114001 未扫 / 50114002 已扫待确认 / 20000000 成功并给 alt
  3. sso/login.php 用 alt 换 crossDomainUrlList
  4. 依次访问 crossDomainUrlList，服务端 Set-Cookie 写入 session
"""

import json
import re
import time

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
ENTRY = "miniblog"

RC_WAIT = 50114001
RC_SCANNED = 50114002
RC_OK = 20000000


class QrLoginError(RuntimeError):
    pass


def _parse_jsonp(text: str) -> dict:
    """接口返回 window.STK_xxx && STK_xxx({...}); 抠出 JSON。"""
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise QrLoginError(f"返回里没有 JSON：{text[:120]}")
    return json.loads(m.group(0))


class QrLogin:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Referer": "https://weibo.com/",
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        self.qrid = None
        self.image = None
        self.created = 0.0
        self.finished = False

    # ---------- 第一步：要二维码 ----------

    def start(self):
        ts = int(time.time() * 1000)
        r = self.s.get("https://login.sina.com.cn/sso/qrcode/image",
                       params={"entry": ENTRY, "size": 180, "callback": f"STK_{ts}"},
                       timeout=15)
        d = _parse_jsonp(r.text)
        if d.get("retcode") != RC_OK:
            raise QrLoginError(f"取二维码失败：{d.get('msg') or d}")
        data = d.get("data") or {}
        self.qrid = data.get("qrid")
        self.image = data.get("image")
        self.created = time.time()
        if not self.qrid or not self.image:
            raise QrLoginError(f"二维码数据不完整：{data}")
        return {"qrid": self.qrid, "image": self.image}

    # ---------- 第二步：轮询 ----------

    def poll(self):
        if not self.qrid:
            raise QrLoginError("还没调用 start()")
        ts = int(time.time() * 1000)
        r = self.s.get("https://login.sina.com.cn/sso/qrcode/check",
                       params={"entry": ENTRY, "qrid": self.qrid, "callback": f"STK_{ts}"},
                       timeout=15)
        d = _parse_jsonp(r.text)
        rc = d.get("retcode")
        if rc == RC_WAIT:
            return {"status": "wait"}
        if rc == RC_SCANNED:
            return {"status": "scanned"}
        if rc == RC_OK:
            alt = (d.get("data") or {}).get("alt")
            if not alt:
                return {"status": "error", "msg": "登录成功但没拿到 alt"}
            cookies = self._finish(alt)
            self.finished = True
            return {"status": "ok", "cookies": cookies}
        return {"status": "error", "msg": f"retcode={rc} {d.get('msg') or ''}".strip()}

    # ---------- 第三步：换 cookie ----------

    def _finish(self, alt: str):
        ts = int(time.time() * 1000)
        r = self.s.get("https://login.sina.com.cn/sso/login.php",
                       params={"entry": ENTRY, "returntype": "TEXT", "crossdomain": "1",
                               "cdult": "3", "domain": "weibo.com", "alt": alt,
                               "saveticket": "1", "callback": f"STK_{ts}"},
                       timeout=20)
        urls = []
        try:
            d = _parse_jsonp(r.text)
            data = d.get("data") if isinstance(d, dict) else None
            if isinstance(data, dict):
                urls = data.get("crossDomainUrlList") or []
            if not urls and isinstance(d, dict):
                urls = d.get("crossDomainUrlList") or []
        except Exception:
            pass
        if not urls:
            # 兜底：从响应文本里抠出 URL
            urls = [u for u in re.findall(r"https?://[^\"'\s,}]+", r.text)][:6]

        for u in urls:
            try:
                self.s.get(u, timeout=15, allow_redirects=True)
            except Exception:
                continue

        return self.cookies()

    # ---------- 输出 ----------

    def cookies(self):
        out = []
        for c in self.s.cookies:
            dom = c.domain or ""
            if "weibo" not in dom and "sina" not in dom:
                continue
            domain = dom if dom.startswith(".") else "." + dom
            out.append({
                "name": c.name,
                "value": c.value,
                "domain": domain,
                "path": c.path or "/",
                "expires": c.expires or -1,
                "httpOnly": False,
                "secure": bool(c.secure),
            })
        return out


if __name__ == "__main__":
    q = QrLogin()
    info = q.start()
    print("二维码图片地址：")
    print(info["image"])
    print("\n用手机微博扫码，脚本会轮询 120 秒…\n")
    t0 = time.time()
    while time.time() - t0 < 120:
        st = q.poll()
        print(f"  [{int(time.time() - t0):3d}s] {st.get('status')} {st.get('msg', '')}")
        if st["status"] == "ok":
            cs = st["cookies"]
            print(f"\n登录成功，拿到 {len(cs)} 条 cookie：{sorted({c['name'] for c in cs})}")
            break
        if st["status"] == "error":
            break
        time.sleep(2)
