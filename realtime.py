"""实时消息通道：优先 WebSocket，失败自动降级为 HTTP 长轮询。

官方网页版收消息用的是 CometD（Bayeux）协议，传输层是 WebSocket
（wss://web.im.weibo.com/im），流程：
    握手 /meta/handshake  →  订阅 /im/<自己的uid>  →  反复 /meta/connect
服务端在 connect 回执里给 advice={interval:0, timeout:170000}，
每次 connect 返回后必须立刻发下一次 —— 这就是唯一的保活机制，协议没有 ping 心跳。

设计要点：
- 优先复刻网页版的 WebSocket；握手失败连续 3 次则降级为 long-polling（同一协议，只是传输不同）
- connect 循环本身就是心跳：空闲约 170 秒返回一次，收到消息则立刻返回
- 看门狗：超过 STALL_TIMEOUT 秒没有任何帧，判定假死，断开重连
- 断线指数退避重连，登录态失效单独分类，避免无意义重试
- 时长一律用 monotonic 时钟，避免系统时间跳变（本机会发生）误判
"""

import base64
import json
import ssl
import sys
import threading
import time
from pathlib import Path

import certifi
import requests

try:
    import websocket
except ImportError:                      # 没装 websocket-client 时纯长轮询也能跑
    websocket = None

sys.path.insert(0, str(Path(__file__).parent))
from paths import data_dir, resource_dir  # noqa: E402
from weibo_api import UA, LoginRequired, WeiboClient  # noqa: E402

COMET_URL = "https://web.im.weibo.com/im"
COMET_WS = "wss://web.im.weibo.com/im"
CONNECT_TIMEOUT = 185      # 长轮询：服务端 advice.timeout 是 170 秒，留一点余量
WS_RECV_TIMEOUT = 1.0      # WebSocket 单次 recv 超时，用于定期检查停止信号与看门狗
STALL_TIMEOUT = 240        # 超过这么久没收到任何帧就判定假死
WS_FAIL_LIMIT = 3          # WebSocket 连续握手失败几次后降级长轮询
BACKOFF = [2, 5, 10, 20, 40, 60]

# web.im.weibo.com 只下发叶子证书、不带中间证书。浏览器会按叶子证书里的
# AIA 地址（cacerts.digicert.cn）自动补齐并缓存，Python 的 ssl 不做这件事，于是链
# 校验停在「unable to get local issuer certificate」。把这张中间证书内置进来，
# 和 certifi 的根证书合并成一个 bundle，推送链路就能继续走完整校验，不必降级成 CERT_NONE。
INTERMEDIATE_PEM = (resource_dir() / "certs"
                    / "geotrust-g2-tls-cn-rsa4096-sha256-2022-ca1.pem")

_bundle_lock = threading.Lock()
_bundle_path = None


def ca_bundle():
    """certifi 根证书 + 微博缺失的中间证书，合并成一个 PEM 文件（按需生成，路径缓存）。

    返回路径；内置证书缺失或写不进磁盘时返回 None，调用方退回系统默认证书库。
    """
    global _bundle_path
    with _bundle_lock:
        if _bundle_path and Path(_bundle_path).exists():
            return _bundle_path
        try:
            inter = INTERMEDIATE_PEM.read_text("utf-8")
        except OSError:
            return None
        try:
            base = Path(certifi.where()).read_text("utf-8")
        except Exception:
            base = ""
        if "BEGIN CERTIFICATE" not in inter:
            return None
        out = data_dir() / "ca-bundle.pem"
        text = base.strip() + "\n" + inter.strip() + "\n"
        try:
            if not out.exists() or out.read_text("utf-8") != text:
                out.write_text(text, "utf-8")
        except OSError:
            return None
        _bundle_path = str(out)
        return _bundle_path


def verified_context():
    """校验模式下的 SSLContext：根证书用合并后的 bundle（含缺的中间证书）。"""
    bundle = ca_bundle()
    if bundle:
        try:
            return ssl.create_default_context(cafile=bundle)
        except Exception:
            pass
    ctx = ssl.create_default_context()
    try:                                  # 根证书走系统库，只补中间证书
        ctx.load_verify_locations(cadata=INTERMEDIATE_PEM.read_text("utf-8"))
    except Exception:
        pass
    return ctx


def self_uid(cookies) -> str | None:
    """从 tgc cookie 里取自己的 uid：TGT-<base64(uid)>-<过期时间>。"""
    for c in cookies:
        name = c.name if hasattr(c, "name") else c.get("name")
        value = c.value if hasattr(c, "value") else c.get("value", "")
        if name != "tgc" or not value:
            continue
        core = value.split("-")
        if len(core) < 2:
            continue
        try:
            raw = base64.b64decode(core[1] + "=" * (-len(core[1]) % 4))
            uid = raw.decode("utf-8", "ignore").strip()
        except Exception:
            continue
        if uid.isdigit():
            return uid
    return None


class Realtime:
    """CometD 客户端：默认 WebSocket，失败降级长轮询；每帧通过 on_event 交出去。"""

    def __init__(self, client: WeiboClient, on_event=None, on_status=None,
                 on_login_expired=None):
        self.client = client
        self.on_event = on_event or (lambda payload: None)
        self.on_status = on_status or (lambda state: None)
        self.on_login_expired = on_login_expired
        # 独立 session（自己的超时/证书策略），但共享同一个 cookie jar，
        # 这样服务端刷新的 cookie 仍然会加密写回 cookies.dat
        self.s = requests.Session()
        self.s.cookies = client.s.cookies
        self.s.headers.update(client.s.headers)
        # 推送域名缺中间证书，长轮询走这里时用合并后的 bundle，默认就是校验状态
        _bundle = ca_bundle()
        if _bundle:
            self.s.verify = _bundle
        self.insecure = False
        self.ws = None
        self.ws_fail = 0
        self._stop = threading.Event()
        self._thread = None
        self._last_mono = 0.0
        self.cid = None
        self.uid = None
        self.state = {
            "running": False,
            "connected": False,
            "transport": "websocket" if websocket else "long-polling",
            "uid": None,
            "frames": 0,
            "messages": 0,
            "connects": 0,
            "last_frame": 0.0,
            "error": "",
        }

    # ---------- 生命周期 ----------

    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="realtime", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()

    def status(self):
        st = dict(self.state)
        st["running"] = bool(self._thread and self._thread.is_alive()
                             and not self._stop.is_set())
        st["age"] = round(time.monotonic() - self._last_mono, 1) if self._last_mono else None
        return st

    def _set(self, **kw):
        self.state.update(kw)
        try:
            self.on_status(self.status())
        except Exception:
            pass

    def _mark_frame(self):
        self._last_mono = time.monotonic()
        self.state["last_frame"] = time.time()

    # ---------- 主循环 ----------

    def _run(self):
        self._set(running=True)
        backoff_idx = 0
        while not self._stop.is_set():
            try:
                if self.state["transport"] == "websocket":
                    self._ws_session()          # 正常只在 stop 时返回
                else:
                    self._lp_step()             # 一次握手 + 一次 connect
                backoff_idx = 0
            except LoginRequired as e:
                self._set(connected=False, error=f"登录态失效：{e}")
                print(f"[realtime] 登录态失效：{e}", flush=True)
                self.cid = None
                self._close_ws()
                if self.on_login_expired is not None:
                    # 上层统一停推送 + 广播给界面，不必再每 30 秒空转重试
                    try:
                        self.on_login_expired(str(e))
                    except Exception:
                        pass
                    return
                self._sleep(30)
            except Exception as e:
                self._set(connected=False, error=f"{type(e).__name__}: {str(e)[:120]}")
                print(f"[realtime] 连接中断（{self.state['transport']}）："
                      f"{type(e).__name__}: {str(e)[:120]}", flush=True)
                self.cid = None
                self._close_ws()
                if self.state["transport"] == "websocket":
                    self.ws_fail += 1
                    if self.ws_fail >= WS_FAIL_LIMIT:
                        print("[realtime] WebSocket 连续失败，自动降级为长轮询", flush=True)
                        self._set(transport="long-polling")
                        self.ws_fail = 0
                        self._sleep(1)
                        continue
                self._sleep(BACKOFF[min(backoff_idx, len(BACKOFF) - 1)])
                backoff_idx += 1
        self._close_ws()
        self._set(running=False, connected=False)

    def _sleep(self, sec):
        self._stop.wait(sec)

    # ---------- WebSocket 传输 ----------

    def _cookie_header(self):
        """按域名/路径筛出真正该发给 web.im.weibo.com 的 cookie。"""
        try:
            prep = self.s.prepare_request(requests.Request("GET", COMET_URL))
            return prep.headers.get("Cookie", "")
        except Exception:
            return "; ".join(f"{c.name}={c.value}" for c in self.s.cookies)

    def _ws_open(self):
        if websocket is None:
            raise RuntimeError("未安装 websocket-client")
        cookie = self._cookie_header()
        headers = ["Origin: https://api.weibo.com",
                   "Referer: https://api.weibo.com/chat",
                   f"User-Agent: {UA}"]

        def connect(sslopt):
            return websocket.create_connection(
                COMET_WS, timeout=15, header=headers, cookie=cookie,
                sslopt=sslopt, enable_multithread=False)

        sslopt = ({"cert_reqs": ssl.CERT_NONE, "check_hostname": False}
                  if self.insecure else {"context": verified_context()})
        try:
            self.ws = connect(sslopt)
        except websocket.WebSocketBadStatusException as e:
            code = getattr(e, "status_code", 0)
            if code in (401, 403):
                raise LoginRequired(f"WebSocket 握手 HTTP {code}")
            raise
        except Exception as e:
            # 内置了中间证书仍然校验失败：多半是微博换了 CA，或中间有代理做 TLS 中间人。
            # 只是推送通道，降级重试一次并说清原因（不改动普通接口的证书策略）。
            if not self.insecure and ("certificate" in str(e).lower()
                                      or isinstance(e, ssl.SSLError)):
                self.insecure = True
                print("[realtime] TLS 校验失败（证书链不完整或已被代理替换），"
                      f"本轮推送临时跳过证书校验：{e}", flush=True)
                try:
                    import urllib3
                    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                except Exception:
                    pass
                self.ws = connect({"cert_reqs": ssl.CERT_NONE, "check_hostname": False})
            else:
                raise

        self.ws.settimeout(15)
        self.ws.send(json.dumps([{
            "channel": "/meta/handshake", "version": "1.0", "minimumVersion": "1.0",
            "supportedConnectionTypes": ["websocket", "long-polling"], "id": "1",
        }]))
        first = self._ws_wait("/meta/handshake", 15)
        if not first.get("successful"):
            raise RuntimeError(f"握手失败: {json.dumps(first, ensure_ascii=False)[:160]}")
        self.cid = first["clientId"]

        self.uid = self.uid or self_uid(self.s.cookies)
        if not self.uid:
            raise LoginRequired("无法从 cookie 解析出自身 uid，请重新登录")

        self.ws.send(json.dumps([{
            "channel": "/meta/subscribe", "clientId": self.cid,
            "subscription": f"/im/{self.uid}", "id": "2",
        }]))
        sub = self._ws_wait("/meta/subscribe", 15)
        if not sub.get("successful"):
            raise RuntimeError(f"订阅失败: {json.dumps(sub, ensure_ascii=False)[:160]}")

        self.state["connects"] = 0
        self._ws_send_connect()
        self.ws.settimeout(WS_RECV_TIMEOUT)

    def _ws_wait(self, channel, timeout):
        """在握手阶段等指定 channel 的回执，顺带处理其它帧。"""
        deadline = time.monotonic() + timeout
        while not self._stop.is_set():
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise RuntimeError(f"等待 {channel} 超时")
            self.ws.settimeout(min(5.0, max(0.5, remain)))
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except websocket.WebSocketConnectionClosedException as e:
                raise RuntimeError(f"连接被服务端关闭: {e}")
            if not raw:
                continue
            self._mark_frame()
            for f in self._frames(raw):
                if f.get("channel") == channel:
                    return f
                self._handle(f)
        raise RuntimeError("已停止")

    def _ws_send_connect(self):
        self.state["connects"] += 1
        self.ws.send(json.dumps([{
            "channel": "/meta/connect", "connectionType": "websocket",
            "clientId": self.cid, "id": str(self.state["connects"] + 2),
        }]))

    def _ws_session(self):
        self._ws_open()
        self.ws_fail = 0
        self._mark_frame()
        self._set(connected=True, uid=self.uid, transport="websocket", error="")
        print(f"[realtime] 已连接 WebSocket 推送 uid={self.uid}", flush=True)
        try:
            while not self._stop.is_set():
                if time.monotonic() - self._last_mono > STALL_TIMEOUT:
                    raise RuntimeError(f"超过 {STALL_TIMEOUT} 秒没有任何帧，判定假死")
                try:
                    raw = self.ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                except websocket.WebSocketConnectionClosedException as e:
                    raise RuntimeError(f"连接被服务端关闭: {e}")
                if not raw:
                    continue
                self._mark_frame()
                for f in self._frames(raw):
                    self._handle(f)
        finally:
            self._close_ws()

    def _frames(self, raw):
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "ignore")
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        return data if isinstance(data, list) else [data]

    def _close_ws(self):
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                ws.close(timeout=1)
            except Exception:
                pass

    # ---------- 长轮询传输（降级用） ----------

    def _post(self, frames):
        body = json.dumps(frames)
        headers = {"Content-Type": "application/json;charset=UTF-8",
                   "Referer": "https://api.weibo.com/chat",
                   "Origin": "https://api.weibo.com",
                   "User-Agent": UA}
        try:
            r = self.s.post(COMET_URL, data=body, timeout=CONNECT_TIMEOUT,
                            headers=headers)
        except requests.exceptions.SSLError as e:
            if self.insecure:
                raise
            self.insecure = True
            print("[realtime] TLS 校验失败（证书链不完整或已被代理替换），"
                  f"本轮长轮询临时跳过证书校验：{e}", flush=True)
            try:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:
                pass
            self.s.verify = False
            r = self.s.post(COMET_URL, data=body, timeout=CONNECT_TIMEOUT,
                            headers=headers)
        if r.status_code in (401, 403):
            raise LoginRequired(f"HTTP {r.status_code}")
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
        try:
            return json.loads(r.text)
        except ValueError:
            raise RuntimeError(f"非 JSON 响应: {r.text[:120]}")

    def _lp_handshake(self):
        frames = self._post([{"channel": "/meta/handshake", "version": "1.0",
                              "minimumVersion": "0.9",
                              "supportedConnectionTypes": ["long-polling"],
                              "id": "1"}])
        first = frames[0] if frames else {}
        if not first.get("successful"):
            raise RuntimeError(f"握手失败: {json.dumps(first, ensure_ascii=False)[:160]}")
        self.cid = first["clientId"]

        self.uid = self.uid or self_uid(self.s.cookies)
        if not self.uid:
            raise LoginRequired("无法从 cookie 解析出自身 uid，请重新登录")

        sub = self._post([{"channel": "/meta/subscribe", "clientId": self.cid,
                           "subscription": f"/im/{self.uid}", "id": "2"}])
        ok = bool(sub and sub[0].get("successful"))
        if not ok:
            raise RuntimeError(f"订阅失败: {json.dumps(sub, ensure_ascii=False)[:160]}")
        print(f"[realtime] 已连接长轮询推送 uid={self.uid}", flush=True)
        self._mark_frame()
        self._set(connected=True, uid=self.uid, transport="long-polling", error="")

    def _lp_connect(self):
        self.state["connects"] += 1
        frames = self._post([{"channel": "/meta/connect", "clientId": self.cid,
                              "connectionType": "long-polling",
                              "id": str(self.state["connects"] + 2)}])
        return frames or []

    def _lp_step(self):
        stale = (self._last_mono and time.monotonic() - self._last_mono > STALL_TIMEOUT)
        if not self.cid or stale:
            if stale:
                print("[realtime] 长时间无帧，判定假死，重新连接", flush=True)
            self.cid = None
            self._set(connected=False)
            self._lp_handshake()

        t0 = time.monotonic()
        frames = self._lp_connect()
        self._mark_frame()
        self._set(connected=True, transport="long-polling", error="")

        got = False
        for f in frames:
            if self._handle(f):
                got = True
        if not got and time.monotonic() - t0 < 1.0:
            self._sleep(0.6)   # 服务端立刻空返回时避免空转

    # ---------- 帧处理 ----------

    def _handle(self, frame) -> bool:
        channel = frame.get("channel") or ""
        if channel.startswith("/meta/"):
            if channel == "/meta/connect":
                if not frame.get("successful"):
                    raise RuntimeError("connect 返回 unsuccessful")
                if self.state["transport"] == "websocket":
                    self._ws_send_connect()      # connect 循环：返回即重发
            elif not frame.get("successful"):
                raise RuntimeError(f"{channel} 失败")
            return False
        if channel != f"/im/{self.uid}":
            return False

        self.state["frames"] += 1
        payload = frame.get("data")
        if not payload:
            return False
        self.state["messages"] += 1
        try:
            self.on_event(payload)
        except Exception as e:
            print(f"[realtime] 处理推送出错：{type(e).__name__}: {e}", flush=True)
        return True


if __name__ == "__main__":
    # 命令行自测：挂 60 秒，打印传输方式与收到的每一条推送
    client = WeiboClient(verbose=True)
    rt = Realtime(client, on_event=lambda p: print("PUSH", json.dumps(p, ensure_ascii=False)[:300],
                                                   flush=True))
    rt.start()
    print("uid =", rt.uid or self_uid(client.s.cookies), flush=True)
    try:
        time.sleep(60)
    except KeyboardInterrupt:
        pass
    rt.stop()
    print("状态:", json.dumps(rt.status(), ensure_ascii=False))
