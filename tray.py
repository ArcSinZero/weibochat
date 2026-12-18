"""系统托盘图标（最小化到托盘用）。

不引入 pystray / Pillow：pywebview 在 Windows 上本来就跑在 WinForms 里
（pythonnet 已在依赖里），`System.Windows.Forms.NotifyIcon` 直接可用。

线程约束：NotifyIcon 靠窗体的消息泵收发点击，必须建在 UI 线程上，
所以下面的创建 / 显示 / 销毁全部用 form.Invoke 送回 UI 线程。
"""

from pathlib import Path

from version import APP_NAME as TITLE  # 界面显示名统一从 version.py 读，保持中文


class Tray:
    """一个托盘图标 + 右键菜单（显示主界面 / 退出）。

    创建失败不抛异常给调用方，用 `show()` 的返回值表示成功与否——
    拿不到托盘就必须退回「直接关窗」，否则窗口一隐藏就再也叫不回来。
    """

    def __init__(self, window, icon_path, on_show, on_quit, tooltip=None,
                 flash_enabled=True, on_toggle_flash=None):
        self.window = window
        self.icon_path = Path(icon_path)
        self.on_show = on_show
        self.on_quit = on_quit
        self.tooltip = (tooltip or TITLE)[:63]   # NotifyIcon.Text 上限 63 字符
        self.flash_enabled = bool(flash_enabled)  # 新消息闪烁开关（右键菜单可切）
        self.on_toggle_flash = on_toggle_flash    # fn(enabled) 落库回调
        self._icon = None
        self._menu = None
        self._items = []      # 菜单项 / 事件委托都要留引用，否则被 GC 掉点了没反应
        self._mi_flash = None
        self._ico = None
        # 闪烁资源（都在 UI 线程建，见 build）。缺任何一个都只是「不闪」，托盘照常可用
        self._timer = None
        self._blank_icon = None
        self._blank_bmp = None   # 保活 GetHicon 的位图，防止透明图标句柄被回收
        self._blinking = False   # 是否正在闪烁
        self._blank_now = False  # 当前这一帧是否显示透明图标

    # —— UI 线程投递 ——
    def _on_ui(self, fn):
        from System import Action
        self.window.native.Invoke(Action(fn))

    def _ns(self):
        """延迟取 .NET 类型：backend 起来之前 clr 还没加载好。"""
        import clr
        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        from System.Drawing import Bitmap, Icon, SystemIcons
        from System.Windows.Forms import (ContextMenuStrip, NotifyIcon,
                                          Timer, ToolStripMenuItem, ToolStripSeparator)
        return (ContextMenuStrip, NotifyIcon, Timer, ToolStripMenuItem,
                ToolStripSeparator, Bitmap, Icon, SystemIcons)

    def _on_mouse_up(self, sender, e):
        """只认左键。

        右键不在这里处理：菜单由 NotifyIcon.ContextMenuStrip 自己弹，
        我们一旦在右键时 show() 窗口，Activate 会把菜单顶掉。
        """
        try:
            from System.Windows.Forms import MouseButtons
            if e.Button == MouseButtons.Left:
                self.on_show()
        except Exception:
            pass

    # —— 新消息闪烁 ——
    def _on_flash_tick(self, sender, e):
        """定时器回调（UI 线程）：在正常图标与透明图标间来回切。"""
        if self._icon is None:
            return
        try:
            self._blank_now = not self._blank_now
            self._icon.Icon = self._blank_icon if self._blank_now else self._ico
        except Exception:
            pass

    def _on_toggle_flash(self, checked):
        """右键菜单点了「新消息闪烁提示」：存偏好，关掉时立刻收尾闪烁。"""
        enabled = bool(checked)
        self.flash_enabled = enabled
        if not enabled:
            self.stop_flash()
        cb = self.on_toggle_flash
        if cb:
            try:
                cb(enabled)
            except Exception:
                pass

    def set_flash_enabled(self, enabled):
        """外部（页面设置）改开关：同步内部状态与菜单勾选，关掉时停闪。"""
        self.flash_enabled = bool(enabled)
        if self._mi_flash is not None:
            try:
                self._on_ui(lambda: setattr(self._mi_flash, "Checked", self.flash_enabled))
            except Exception:
                pass
        if not self.flash_enabled:
            self.stop_flash()

    def flash(self):
        """收到他人新消息 → 开始闪烁（线程安全，可在推送线程调用）。"""
        if not self.flash_enabled:
            return
        def _start():
            if self._icon is None or self._timer is None or self._blinking:
                return              # 托盘/定时器没建起来，或已经在闪
            try:
                self._blinking = True
                self._blank_now = False
                self._icon.Icon = self._ico
                self._timer.Start()
            except Exception:
                self._blinking = False
        try:
            self._on_ui(_start)
        except Exception:
            pass

    def stop_flash(self):
        """停止闪烁并恢复默认图标（线程安全）。"""
        def _stop():
            self._blinking = False
            self._blank_now = False
            if self._icon is None:
                return
            try:
                if self._timer is not None:
                    self._timer.Stop()
                self._icon.Icon = self._ico
            except Exception:
                pass
        try:
            self._on_ui(_stop)
        except Exception:
            pass

    @property
    def alive(self):
        return self._icon is not None

    def show(self) -> bool:
        """显示托盘图标（首次调用会创建）。成功返回 True。"""
        if self._icon is not None:
            def _reshow():
                self._icon.Visible = True
            try:
                self._on_ui(_reshow)
                return True
            except Exception:
                return False

        built = []

        def build():
            try:
                (ContextMenuStrip, NotifyIcon, Timer, ToolStripMenuItem,
                 ToolStripSeparator, Bitmap, Icon, SystemIcons) = self._ns()

                menu = ContextMenuStrip()
                mi_show = ToolStripMenuItem("显示主界面")
                mi_flash = ToolStripMenuItem("新消息闪烁提示")
                mi_flash.CheckOnClick = True        # 点一下自动在勾选/不勾选间切换
                mi_flash.Checked = self.flash_enabled
                mi_quit = ToolStripMenuItem("退出")
                # 菜单点击在 UI 线程触发；真正的动作丢回调用方处理
                mi_show.Click += lambda s, e: self.on_show()
                mi_flash.Click += lambda s, e: self._on_toggle_flash(mi_flash.Checked)
                mi_quit.Click += lambda s, e: self.on_quit()
                menu.Items.Add(mi_show)
                menu.Items.Add(mi_flash)
                menu.Items.Add(ToolStripSeparator())
                menu.Items.Add(mi_quit)
                self._mi_flash = mi_flash          # 外部改开关时同步勾选态要用

                if self.icon_path.exists():
                    try:
                        ico = Icon(str(self.icon_path))
                    except Exception:
                        ico = SystemIcons.Application
                else:
                    ico = SystemIcons.Application

                ni = NotifyIcon()
                ni.Icon = ico
                ni.Text = self.tooltip
                ni.ContextMenuStrip = menu
                ni.Visible = True
                # 这里必须用 MouseUp + 判断左键，不能用 Click：
                # NotifyIcon.Click 对右键也会触发，而回调里的 window.show() 会 Activate
                # 抢走焦点，刚弹出的右键菜单立刻被顶掉——表现就是「右键两次才有菜单」。
                ni.MouseUp += self._on_mouse_up

                # 闪烁用的透明图标 + 定时器。这一块失败只让「闪烁」不可用，
                # 托盘本体（显示/退出/右键菜单）照常工作，不连累收进托盘。
                try:
                    blank_bmp = Bitmap(16, 16)      # 新建位图默认全透明
                    blank_icon = Icon.FromHandle(blank_bmp.GetHicon())
                    timer = Timer()
                    timer.Interval = 550
                    timer.Tick += self._on_flash_tick
                    self._blank_bmp, self._blank_icon, self._timer = blank_bmp, blank_icon, timer
                except Exception:
                    self._blank_bmp = self._blank_icon = self._timer = None

                self._menu, self._items, self._ico, self._icon = menu, (mi_show, mi_flash, mi_quit), ico, ni
                built.append(True)
            except Exception as e:      # noqa: BLE001 —— 托盘失败不能带崩主程序
                built.append(e)

        try:
            self._on_ui(build)
        except Exception:
            return False

        ok = bool(built) and built[0] is True
        if not ok:
            self._icon = None
        return ok

    def hide(self):
        if self._icon is None:
            return
        def _hide():
            try:
                self._icon.Visible = False
            except Exception:
                pass
        try:
            self._on_ui(_hide)
        except Exception:
            pass

    def dispose(self):
        """退出前收掉图标与闪烁资源，别在任务栏留个死图标。"""
        icon = self._icon
        timer = self._timer
        if icon is None and timer is None:
            return
        def _dispose():
            if timer is not None:
                try:
                    timer.Stop()
                    timer.Dispose()
                except Exception:
                    pass
            if icon is not None:
                try:
                    icon.Icon = self._ico
                    icon.Visible = False
                    icon.Dispose()
                except Exception:
                    pass
        try:
            self._on_ui(_dispose)
        except Exception:
            pass
        self._icon = None
        self._timer = None
        self._blank_icon = None
        self._blank_bmp = None
