# -*- coding: utf-8 -*-
"""登录状态：管理登录凭证的读写、加密落盘与本地判定。

扫码登录本身在 qrlogin.py 里（纯 HTTP，二维码直接显示在界面里），
接口验证在 serve.login_poll 里完成。这里只负责四件事：
凭证在不在、里面有没有 SUB、把拿到的凭证加密写盘、登出时清掉。

存储格式（2026-11-30 起）：DPAPI 加密的 cookies.dat，见 secure_store.py。
明文 cookies.json 只在首次启动时读一次，加密迁移后立刻删除。
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import secure_store  # noqa: E402
from paths import CRED_FILE, LEGACY_COOKIE_FILE  # noqa: E402

SUB_NAMES = ("SUB", "SUBP")


def has_sub(cookies):
    return any(c.get("name") in SUB_NAMES and c.get("value") for c in cookies)


def _normalize(raw):
    """统一成 [{'name':..,'value':..}, ...] 形式（兼容 {name: value} 简写）。"""
    if isinstance(raw, dict):
        return [{"name": k, "value": v} for k, v in raw.items()]
    return raw or []


def migrate_legacy():
    """把明文 cookies.json 加密成 cookies.dat 并删除明文。

    返回是否发生了迁移。解析不了（或空）的旧文件直接删掉，不留明文垃圾。
    """
    if not LEGACY_COOKIE_FILE.exists():
        return False
    try:
        raw = LEGACY_COOKIE_FILE.read_text(encoding="utf-8")
        cookies = _normalize(json.loads(raw))
    except Exception:
        cookies = []
    if cookies:
        try:
            secure_store.write_json(CRED_FILE, cookies)
        except Exception:
            return False      # 加密失败时先保留明文，下次启动再试
    try:
        LEGACY_COOKIE_FILE.unlink()
    except OSError:
        pass
    return bool(cookies)


def load_cookies():
    """读取凭证；没有则返回 None。顺带完成旧明文格式的迁移。"""
    migrate_legacy()
    try:
        raw = secure_store.read_json(CRED_FILE)
    except Exception:
        return None      # 换了机器/账户导致解不开，按未登录处理
    if not raw:
        return None
    return _normalize(raw)


def save_cookies(cookies):
    """加密写入凭证文件（原子替换）。"""
    secure_store.write_json(CRED_FILE, _normalize(cookies))
    # 保险：任何情况下都不该再留下明文副本
    if LEGACY_COOKIE_FILE.exists():
        try:
            LEGACY_COOKIE_FILE.unlink()
        except OSError:
            pass


def clear_cookies():
    """删除登录凭证（登出）。返回是否真的删掉了什么。"""
    removed = False
    for f in (CRED_FILE, LEGACY_COOKIE_FILE):
        try:
            if f.exists():
                f.unlink()
                removed = True
        except OSError:
            pass
    return removed


def local_status():
    """本地判断（不发网络请求）：有凭证文件且能解出 SUB。"""
    cookies = load_cookies()
    return bool(cookies) and has_sub(cookies)
