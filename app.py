"""桌面客户端入口：内置本地服务 + WebView2 窗口，双击即可用。

未登录时主界面会显示扫码登录卡片：二维码由本地服务调微博接口生成，
手机扫码确认后凭证经 DPAPI 加密写入 cookies.dat，页面自动刷新进入聊天列表。

点窗口右上角的叉时不再无脑退出，而是按设置里的「关闭按钮」偏好走：
最小化到托盘 / 直接退出。偏好存在库里（meta 表 close_action）；
**第一次运行时它还是空的**，这时先拦下关闭、弹一次窗让用户选，选完立刻存下，
之后再点叉就按选好的执行，想改去设置 →「关闭按钮」。

用法：
    py app.py                正常启动
    py app.py --smoke        启动 8 秒后自动关闭（自动化验证用）
"""

import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

import serve  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402
from logger import log, setup_logging  # noqa: E402
from paths import data_dir, resource_dir  # noqa: E402
from tray import Tray  # noqa: E402
from version import APP_NAME, APP_VERSION  # noqa: E402

PORT = serve.PORT
TITLE = APP_NAME
VIEWER_URL = f"http://127.0.0.1:{PORT}/"


class App:
    """窗口生命周期：点叉的行为、托盘、以及页面回传的选择。

    点叉走的是 WinForms 的 FormClosing，必须在 UI 线程里同步给出「关不关」。
    所以决策只读本进程就能拿到的偏好（库里的 close_action），需要问用户时
    先取消关闭，再让页面弹它自己的浮层——那一瞬间不能 evaluate_js，
    会和 UI 线程互锁（详见 _ask）。
    """

    def __init__(self):
        self.window = None
        self.tray = None
        self.hidden = False         # 窗口是否不在界面（收进托盘或最小化到任务栏；只有这时新消息才闪图标）
        self.force_exit = False     # 真退出（托盘菜单「退出」/ 页面选了关闭）
        # 新消息 → 托盘闪烁：serve 只管通知，这里决定要不要闪
        serve.set_new_message_hook(self.on_new_message)

    # ---------- 托盘 ----------
    def init_tray(self):
        """启动就把托盘图标挂上（不用等第一次点叉）。

        托盘建不起来（没有通知区域、图标文件缺失等）就静默跳过：这只是个便利入口，
        真到点叉时 to_tray() 还会再试一次，仍然失败就按真实关闭处理。
        """
        if self.tray is not None or self.window is None:
            return
        try:
            t = Tray(self.window, resource_dir() / "icon.ico",
                     on_show=self.restore, on_quit=self.quit, tooltip=TITLE,
                     flash_enabled=serve.get_tray_flash(),
                     on_toggle_flash=serve.set_tray_flash)
            if t.show():
                self.tray = t
        except Exception:
            self.tray = None

    def on_loaded(self):
        """页面加载完成（原生窗体已就绪）后挂托盘图标。"""
        self.init_tray()

    def to_tray(self) -> bool:
        """藏进托盘。托盘建不起来就返回 False，调用方应改成真的关闭。

        宁可关掉也不能留个看不见的窗口——用户没有任何入口能把它叫回来。
        """
        if self.window is None:
            return False
        if self.tray is None:
            self.init_tray()        # 启动时没挂上（当时窗体还没就绪），这里补一次
        if self.tray is None or not self.tray.show():
            self.tray = None
            return False
        try:
            self.window.hide()
        except Exception:
            return False
        self.hidden = True
        return True

    def restore(self):
        # 用户回到界面就算「看到了」：立刻停闪，否则图标会一直闪到手动关闭
        if self.tray is not None:
            self.tray.stop_flash()
        self.hidden = False
        if self.window is not None:
            # show() 只负责把「隐藏」的窗口显示出来，清不掉「最小化到任务栏」：
            # 最小化时窗口 Visible 仍是 true（没 hide），只是 WindowState=Minimized，
            # 对这种窗口调 show() 什么也不会发生。得先把状态还原成 Normal。
            try:
                self.window.restore()   # WindowState: Minimized → Normal
            except Exception:
                pass
            try:
                self.window.show()      # 保证 Visible=true 并 Activate 置前
            except Exception:
                pass

    def on_minimized(self):
        """窗口被最小化到任务栏（系统原生行为，不走 to_tray）。

        这也算「用户不在界面」，纳入新消息闪托盘的条件。
        事件回调在独立线程执行，这里只改标志，不碰 UI。
        """
        self.hidden = True

    def on_restored(self):
        """窗口从最小化还原（含点托盘触发的 restore）。

        回到界面就算「看到了」：停闪并清掉 hidden。
        事件回调在独立线程执行，stop_flash 内部会 Invoke 回 UI 线程，安全。
        """
        self.hidden = False
        if self.tray is not None:
            self.tray.stop_flash()

    def on_new_message(self, from_other):
        """serve 在新消息入库后回调；他人消息且窗口不在界面（收进托盘/最小化）时才闪。"""
        if from_other and self.hidden and self.tray is not None:
            self.tray.flash()

    def quit(self):
        self.force_exit = True
        if self.tray is not None:
            self.tray.dispose()
            self.tray = None
        if self.window is not None:
            try:
                self.window.destroy()
            except Exception:
                pass

    # ---------- 关闭 ----------
    def on_closing(self) -> bool:
        """返回 False = 取消这次关闭。"""
        if self.force_exit:
            return True
        action = serve.get_close_action()
        if action == "close":
            return True
        if action == "tray":
            return not self.to_tray()      # 托盘失败 → 照常关
        # 还没选过（第一次点叉）：先取消关闭，浮层交给页面弹
        # （evaluate_js 不能在 UI 线程里调，会和 WebView2 互锁，只能另起线程）
        threading.Thread(target=self._ask, daemon=True).start()
        return False

    def _ask(self, tries=40):
        """叫页面弹出「关闭 / 收进托盘」的选择框；页面还没就绪就直接关。"""
        for _ in range(tries):
            try:
                if self.window.evaluate_js("showCloseDialog()"):
                    return
            except Exception:
                pass
            time.sleep(0.05)
        # 刚启动就点叉时页面可能还没加载完，别把人卡在「点了没反应」上
        self.quit()

    def on_closed(self):
        if self.tray is not None:
            self.tray.dispose()
            self.tray = None


class JsApi:
    """页面通过 window.pywebview.api.* 调进来的入口（pywebview 的 js_api）。

    属性名必须带下划线：pywebview 注入 js_api 时会把对象上「非 callable 且有
    __module__」的属性递归展开成可调用集合，`self.app` 会一路走进 App.window.native
    （pythonnet 的 WinForms 代理，dir() 无穷无尽），直接把启动卡死。
    """

    def __init__(self, app: App):
        self._app = app

    def quit_for_update(self):
        """自动更新：前端确认下载完成后调这里，让主程序干净退出，
        独立更新器等本 PID 退出后再覆盖文件并重启。"""
        self._app.quit()
        return {"ok": True}

    def close_choice(self, action, remember=False):
        """点叉的浮层里选了「最小化到托盘」或「直接关闭」。

        remember=True 表示勾了「记住我的选择」：把这次的选择落库，
        之后点叉直接按它执行、不再弹窗（设置面板里那组单选也是这个值）。
        没勾就只做这次的动作，下次点叉还会问。
        """
        action = str(action or "")
        if action not in ("close", "tray"):
            return {"ok": False, "error": "unknown action"}
        if remember:
            try:
                serve.set_close_action(action)
            except Exception:
                pass        # 存不上最多下次再问一次，这次的动作照做
        if action == "close":
            self._app.quit()
        elif not self._app.to_tray():
            self._app.quit()    # 托盘不可用：别留个看不见的窗口
        return {"ok": True}


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_server() -> ThreadingHTTPServer | None:
    """端口没被占用就自己起一个；已占用则复用（避免重复实例冲突）。"""
    if port_open(PORT):
        return None
    if not serve.DB_PATH.exists():
        serve.get_conn()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for _ in range(40):
        if port_open(PORT):
            break
        time.sleep(0.05)
    return srv


def main():
    import webview

    setup_logging()
    log.info("启动 %s v%s，数据目录 %s", APP_NAME, APP_VERSION, data_dir())

    ensure_server()

    smoke = "--smoke" in sys.argv

    app = App()
    # 始终直接打开主界面：未登录时界面里会显示扫码登录卡片（二维码由本地服务生成）
    window = webview.create_window(
        TITLE, VIEWER_URL,
        width=1280, height=720, min_size=(1280, 720),
        text_select=True,
        js_api=JsApi(app),
    )
    app.window = window
    window.events.closing += app.on_closing
    window.events.closed += app.on_closed
    # 最小化到任务栏与还原：同步 hidden（决定新消息要不要闪托盘）
    window.events.minimized += app.on_minimized
    window.events.restored += app.on_restored
    # 启动即挂托盘：等页面加载完（原生窗体也就绪了）再建 NotifyIcon
    window.events.loaded += app.on_loaded

    if smoke:
        def closer():
            time.sleep(8)
            app.force_exit = True       # 冒烟必须真退，别被关闭策略拦下来
            try:
                window.destroy()
            except Exception:
                pass
        threading.Thread(target=closer, daemon=True).start()

    # WebView2 配置/缓存目录：统一走 data_dir()（exe 同目录的 data/webview，
    # 可用 WB_DATA_DIR 覆盖）。不能用 __file__ 推导——打包后那会指向 internal，
    # 缓存会混进程序文件里（曾导致分发版带上运行时产生的 profile）。
    storage = data_dir() / "webview"
    storage.mkdir(parents=True, exist_ok=True)
    # 窗口图标不在运行时设置：开发版保持默认；exe 由打包参数 --icon icon.ico 嵌入
    webview.start(private_mode=False, storage_path=str(storage))


if __name__ == "__main__":
    main()
