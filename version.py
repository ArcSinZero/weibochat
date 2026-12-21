"""项目标识与版本号 —— 全项目唯一来源。

改版本号时只改这里的 APP_VERSION，其余位置全部从这里读取：
- app.py  ：窗口标题 / 托盘 tooltip（只显示软件名，不显示版本号）
- serve.py：/api/ui_rev 接口把版本号下发给前端
- 前端 index.html：设置面板版本行和侧栏底部版本号从接口动态填，不写死

约定（用户 2026-12-16 定）：
- 界面显示名保留中文「微博聊天」，不改成 weibochat。
- weibochat 只作为仓库名 / 内部标识，供开源与将来的自动更新使用。
"""

# GitHub 仓库名 / 内部标识（开源、自动更新接口用）
REPO_NAME = "weibochat"

# GitHub 完整仓库路径（owner/name）：拼 Releases API 和网页地址必须用这个，
# 只写裸仓库名会得到 404。
REPO_SLUG = "ArcSinZero/weibochat"

# 界面显示的软件名（保持中文，不改）
APP_NAME = "微博聊天"

# 软件版本号：语义化 x.y.z
# PATCH=修 bug / 文案样式，MINOR=新增可见功能，MAJOR=不兼容大改
APP_VERSION = "1.2.0"
