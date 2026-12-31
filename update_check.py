"""检查 GitHub Releases 上的新版本（只读，零第三方依赖）。

设计要点：
- 用标准库 urllib 请求 GitHub Releases API，跟随 Releases 的资产列表；
- 仓库是 Public，匿名即可读；带 User-Agent 是 GitHub API 的硬性要求；
- 结果缓存进 meta 表 30 分钟，避免每次开设置都打 GitHub（匿名限流 60 次/小时）；
- 没有任何 Release（404）是正常状态，返回 status='no_release'，不报错；
- 自动更新需要发布一个 .zip 资产（Python 标准库 zipfile 能解压，7z 不能），
  本模块优先挑 .zip；只有 .7z 时仍报告有新版本，但 asset 为 None，界面提示手动下载。
"""

import json
import time
import urllib.error
import urllib.request

from version import APP_VERSION, REPO_NAME, REPO_SLUG

API_LATEST = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
CACHE_KEY = "update_check_cache"
CACHE_TTL = 30 * 60          # 30 分钟
REQUEST_TIMEOUT = 8          # 秒


def parse_ver(s):
    """'v1.2.1' / '1.2.1-beta' → (1, 2, 1)；解析不出来返回 None。"""
    if not s:
        return None
    s = str(s).strip().lstrip("vV")
    parts = []
    for chunk in s.split(".")[:3]:
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else None


def _newer(latest, current):
    """latest 是否严格大于 current；版本串解析不了时返回 False（保守）。"""
    a, b = parse_ver(latest), parse_ver(current)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _pick_asset(assets):
    """从 Releases 资产里挑一个适合自动更新的 .zip，返回 (name, url, size)。

    Python 标准库只能解 zip，所以只认 .zip。优先名字里带 weibochat v / win /
    微博 / windows 的，避免误选源码包。没有 .zip 时返回 (None, None, None)。
    """
    zips = [a for a in (assets or [])
            if str(a.get("name", "")).lower().endswith(".zip")]
    if not zips:
        return None, None, None
    def score(a):
        n = str(a.get("name", "")).lower()
        return (("win" in n or "微博" in n or "windows" in n
                 or n.startswith("weibochat v")), -len(n))
    a = sorted(zips, key=score, reverse=True)[0]
    return a.get("name"), a.get("browser_download_url"), a.get("size")


def _fetch(timeout=REQUEST_TIMEOUT):
    """请求 GitHub API。返回 (payload, error, status)。"""
    req = urllib.request.Request(API_LATEST, headers={
        "User-Agent": f"{REPO_NAME}/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")), None, "ok"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None, "no_release"
        return None, f"GitHub 返回 HTTP {e.code}", "error"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", "error"


def _blank(current, status, error=None):
    return {
        "ok": status != "error", "status": status, "current": current,
        "latest": None, "available": False, "notes": "", "published_at": "",
        "asset_name": None, "asset_url": None, "asset_size": None,
        "url": f"https://github.com/{REPO_SLUG}/releases", "error": error,
    }


def check_for_update(current=APP_VERSION, force=False, conn=None, timeout=REQUEST_TIMEOUT):
    """检查新版本。返回结果字典（结构见 _blank）。

    conn 可选：传入 serve.py 的数据库连接以读写缓存；不传则自己开一个。
    force=True 时忽略缓存重新请求（界面上「检查更新」按钮用）。
    """
    own_conn = False
    if conn is None:
        from store import get_conn
        conn = get_conn()
        own_conn = True
    try:
        if not force:
            raw = _cache_read(conn, current)
            if raw:
                d = dict(raw)
                d["cached"] = True
                return d
        payload, error, status = _fetch(timeout)
        if status != "ok":
            d = _blank(current, status, error)
        else:
            latest = str(payload.get("tag_name") or "").strip()
            name, url, size = _pick_asset(payload.get("assets"))
            d = {
                "ok": True, "status": "ok", "current": current, "latest": latest,
                "available": bool(_newer(latest, current)),
                "notes": str(payload.get("body") or "").strip(),
                "published_at": str(payload.get("published_at") or ""),
                "asset_name": name, "asset_url": url, "asset_size": size,
                "url": payload.get("html_url") or f"https://github.com/{REPO_SLUG}/releases",
                "error": None,
            }
        d["cached"] = False
        # 只缓存成功的 Release 信息；网络错误不缓存，避免恢复网络后仍报失败
        if d["ok"]:
            _cache_write(conn, d)
        return d
    finally:
        if own_conn:
            conn.close()


def _cache_read(conn, current=None):
    """读缓存的远端 Release 信息，current / available 一律按当前运行的版本实时重算。

    data/ 在自动更新时会被保留，所以 1.3.0 写下的缓存会带进 1.3.1；
    若直接返回旧缓存里的 current 和 available，升级完成后仍会显示
    「v1.3.0 → v1.3.1」和更新红点，直到 30 分钟缓存过期。
    """
    try:
        from store import get_meta
        raw = get_meta(conn, CACHE_KEY)
        if not raw:
            return None
        d = json.loads(raw)
        if not isinstance(d, dict) or "ts" not in d:
            return None
        if time.time() - float(d["ts"]) > CACHE_TTL:
            return None
        data = d.get("data")
        if not isinstance(data, dict) or not data.get("ok") or data.get("status") != "ok":
            return None
        data = dict(data)
        if current is not None:
            data["current"] = current
            data["available"] = bool(_newer(data.get("latest"), current))
        return data
    except Exception:
        return None


def _cache_write(conn, data):
    try:
        from store import set_meta
        set_meta(conn, CACHE_KEY, json.dumps(
            {"ts": time.time(), "data": data}, ensure_ascii=False))
    except Exception:
        pass
