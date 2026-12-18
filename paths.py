"""统一路径解析：源码运行时用项目目录，打包成 exe 后用 exe 所在目录。"""

import os
import sys
from pathlib import Path


def app_root() -> Path:
    """可写数据所在的根目录（chat.db、cookies.dat、user_data）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


def data_dir() -> Path:
    """数据库等数据文件目录，可用环境变量 WB_DATA_DIR 覆盖。"""
    env = os.environ.get("WB_DATA_DIR")
    d = Path(env) if env else app_root() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def resource_dir() -> Path:
    """只读静态资源目录（viewer 页面等）：打包后是解压临时目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", ""))
    return Path(__file__).parent


# 登录凭证：DPAPI 加密后的二进制文件（见 secure_store.py）
CRED_FILE = app_root() / "cookies.dat"

# 旧的明文凭证文件，仅用于首次启动时迁移，迁移后会被删除
LEGACY_COOKIE_FILE = app_root() / "cookies.json"
