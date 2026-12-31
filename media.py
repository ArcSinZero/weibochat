"""图片媒体：fid → 本地缓存文件。

实测网页版加载一张图片走两个接口（普通 requests + cookie 即可，无需浏览器）：
  1. meta_query.json?fid=            → 元数据：扩展名、原始大小、各档缩略图地址
                                       （thumbnail_600 的 size=600,484 里带宽高比）
  2. msget_thumbnail?fid=&high=600   → 直接返回图片字节
  3. msget?fid=                      → 原始字节（视频/文件/原图都走它）

策略：
  - 气泡里显示 600px 缩略图（网页版同款），约 80KB/张，2100 张 ≈ 170MB
  - 首次访问时下载，落盘 data/media/<fid>.<ext>，之后直接读文件
  - 不预存原图（单张可达 1.4MB）；点开大图时才取，存成 <fid>.orig.<ext>

⚠ msget_thumbnail 会把长宽比夹进 [5:12, 12:5]：
  超宽横条 1170×202 拿回来是 600×250（左右各切掉一大块，图上的图标和字全没了），
  超长截图 1080×5600 拿回来是 250×600（上下被切）。
  所以气泡缩略图遇到这种「贴边比例」不再用 CDN 裁剪版：改取 msget 原图，
  在本地等比缩到气泡够用的尺寸（<fid>.fit.<ext>，不裁剪）；点开大图仍走
  ensure_original() 取完整原图。
"""

import re
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from paths import data_dir  # noqa: E402
from store import get_media, upsert_media  # noqa: E402

THUMB_SIZE = 600
UA_REFERER = "https://api.weibo.com/chat"
META_API = "https://upload.api.weibo.com/2/mss/meta_query.json"
THUMB_API = "https://upload.api.weibo.com/2/mss/msget_thumbnail"
MSGET_API = "https://upload.api.weibo.com/2/mss/msget"     # 网页版取视频/文件原始字节


class MediaError(RuntimeError):
    pass


def media_dir() -> Path:
    p = data_dir() / "media"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ratio_from_url(url: str):
    """从 size=600,484 里算高宽比。"""
    m = re.search(r"[?&]size=(\d+),(\d+)", url or "")
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    return round(h / w, 4) if w else None


def _img_wh(data):
    """从图片字节里读 (宽, 高)：JPEG / PNG / GIF / WEBP，读不出返回 None。

    只解析文件头，不需要图片库；字节不够（比如只读了前 64KB）也能拿到尺寸。
    """
    if not data:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8X":                       # 扩展格式：24 位宽高各减 1
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return (w, h)
        if kind == b"VP8 ":                       # 有损：找 9D 01 2A 后的 14 位宽高
            i = data.find(b"\x9d\x01\x2a", 20)
            if i > 0 and len(data) >= i + 7:
                w = struct.unpack("<H", data[i + 3:i + 5])[0] & 0x3FFF
                h = struct.unpack("<H", data[i + 5:i + 7])[0] & 0x3FFF
                return (w, h)
        if kind == b"VP8L":
            if len(data) >= 25:
                b = int.from_bytes(data[21:25], "little")
                return ((b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1)
    if data[:2] == b"\xff\xd8":                   # JPEG：跳段找 SOFn
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            m = data[i + 1]
            if m in (0x01,) or 0xD0 <= m <= 0xD9:  # 无长度的标记
                i += 2
                continue
            seg = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return (w, h)
            i += 2 + seg
    return None


def _sniff_ext(data, default="jpg"):
    """按字节头判扩展名（CDN 的 content-type 偶尔不准）。"""
    head = (data or b"")[:12]
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:2] == b"\xff\xd8":
        return "jpg"
    return default


def _download_original(client, fid):
    """msget 取原图字节；失败返回 None（调用方退回缩略图，别让图整个挂掉）。"""
    try:
        r = client.s.get(f"{MSGET_API}?source=209678993&fid={fid}",
                         headers={"Referer": UA_REFERER}, timeout=120)
    except Exception:
        return None
    if r.status_code != 200 or not r.content:
        return None
    return r.content


def fetch_meta(client, fid, gid=None):
    """拿图片元数据。返回 {ext, bytes, ratio, thumb_url}。"""
    url = f"{META_API}?source=209678993&fid={fid}&replace=false"
    r = client.s.get(url, headers={"Referer": UA_REFERER}, timeout=20)
    if r.status_code != 200:
        raise MediaError(f"meta_query HTTP {r.status_code}")
    try:
        data = r.json()
    except Exception:
        raise MediaError("meta_query 返回不是 JSON")
    if not data or not data.get("fid"):
        raise MediaError("meta_query 没有 fid")
    thumb = (data.get(f"thumbnail_{THUMB_SIZE}")
             or data.get("thumbnail_600") or data.get("thumbnail_240") or "")
    if not thumb:
        raise MediaError("meta 里没有缩略图地址")
    # 元数据里的地址可能缺 gid / source / imageType，缺了会 400 auth failed
    if gid and "gid=" not in thumb:
        thumb += f"&gid={gid}"
    if "source=" not in thumb:
        thumb += "&source=209678993"
    if "imageType=" not in thumb:
        thumb += "&imageType=origin"
    return {
        "ext": (data.get("extension") or "jpg").lower(),
        "bytes": data.get("filesize"),
        "ratio": _ratio_from_url(thumb) or _ratio_from_url(data.get("thumbnail_600", "")),
        "thumb_url": thumb,
    }


# CDN 夹取区间 [5:12, 12:5]（高宽比 0.4167 ~ 2.4）：缩略图比例贴到边，
# 说明原图被中心裁剪过（不是原图本来就这么扁/这么长）
CROP_MIN = 5 / 12
CROP_MAX = 12 / 5
CROP_EDGE = 0.012      # size 参数取整带来的误差余量


def _looks_cropped(ratio):
    """缩略图比例是不是正好贴在 CDN 的裁剪边界上（≈ 被裁剪过）。

    注意是「贴着边界」（0.4167±0.012 或 2.4±0.012），不是小于/大于边界：
    我们自己缓存的原图真实比例可能远在边界外侧（如 0.17、5.2），那不是裁剪值。
    """
    if not ratio:
        return False
    return abs(ratio - CROP_MIN) <= CROP_EDGE or abs(ratio - CROP_MAX) <= CROP_EDGE


def _fit_image(data, ext, max_w=900, max_h=1020):
    """超宽/超长图：本地等比缩到 2x 屏气泡够看的尺寸（不裁剪），省内存省磁盘。

    没装 Pillow 或处理失败就原样返回——宁可用大图，也不能丢内容。
    """
    if ext == "gif":
        return data, ext               # 保留动图
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.load()
        w, h = im.size
        if w <= max_w and h <= max_h:
            return data, ext
        s = min(max_w / w, max_h / h)
        im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
        buf = io.BytesIO()
        if ext == "png":
            im.save(buf, "PNG", optimize=True)
        elif ext == "webp":
            im.save(buf, "WEBP", quality=88)
        else:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.save(buf, "JPEG", quality=88, optimize=True)
        out = buf.getvalue()
        return (out, ext) if out else (data, ext)
    except Exception:
        return data, ext


def ensure_thumb(client, conn, fid, gid=None, force=False):
    """确保本地有这张图的气泡缓存，返回 {path, ratio, ext, bytes}。

    普通图用 600px 缩略图（网页版同款，快、省空间）；会被 CDN 裁剪的
    超宽/超长图改走原图等比缩小版（<fid>.fit.<ext>），保证气泡里看到的不是半截。
    「点开看整张」仍走 ensure_original()。
    """
    fid = str(fid)
    row = get_media(conn, fid)
    old_path = None
    if row and row["path"] and not force:
        p = Path(row["path"])
        if p.exists():
            # 旧版缓存：CDN 缩略图比例贴边 = 被裁过（文件名没有 .fit.），重取完整图
            r0 = row["ratio"] or 0
            stale = ".fit." not in p.name and _looks_cropped(r0)
            if not stale:
                return {"path": row["path"], "ratio": row["ratio"],
                        "ext": row["ext"], "bytes": row["bytes"]}
            old_path = p

    meta = fetch_meta(client, fid, gid)
    if _looks_cropped(meta["ratio"]):
        data = _download_original(client, fid)
        if data:
            ext = _sniff_ext(data)
            wh = _img_wh(data)
            real_ratio = round(wh[1] / wh[0], 4) if wh and wh[0] else meta["ratio"]
            fit, ext = _fit_image(data, ext)
            out = media_dir() / f"{fid}.fit.{ext}"
            tmp = out.with_suffix(out.suffix + ".part")
            tmp.write_bytes(fit)
            tmp.replace(out)
            # 旧缓存可能是被裁过的缩略图：ratio/path 必须强制覆盖成完整图这份
            #（upsert_media 的 COALESCE 会保留旧 ratio，不能只用它）
            upsert_media(conn, fid, gid=gid, ext=ext, size=len(fit),
                         ratio=real_ratio, path=str(out), commit=False)
            conn.execute("UPDATE media SET ratio=?, path=?, ext=?, bytes=? WHERE fid=?",
                         (real_ratio, str(out), ext, len(fit), fid))
            conn.commit()
            if old_path and old_path != out:
                try:
                    old_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return {"path": str(out), "ratio": real_ratio, "ext": ext,
                    "bytes": len(fit)}
        # 原图取不到就退回收缩略图（被裁总比没有强）

    r = client.s.get(meta["thumb_url"], headers={"Referer": UA_REFERER}, timeout=30)
    if r.status_code != 200 or not r.content:
        raise MediaError(f"缩略图 HTTP {r.status_code}")
    ctype = (r.headers.get("content-type") or "").lower()
    ext = meta["ext"]
    if "jpeg" in ctype or "jpg" in ctype:
        ext = "jpg"
    elif "png" in ctype:
        ext = "png"
    elif "webp" in ctype:
        ext = "webp"
    elif "gif" in ctype:
        ext = "gif"

    out = media_dir() / f"{fid}.{ext}"
    tmp = out.with_suffix(out.suffix + ".part")
    tmp.write_bytes(r.content)
    tmp.replace(out)
    upsert_media(conn, fid, gid=gid, ext=ext, size=len(r.content),
                 ratio=meta["ratio"], path=str(out))
    return {"path": str(out), "ratio": meta["ratio"], "ext": ext,
            "bytes": len(r.content)}


ORIG_EXTS = ("jpg", "png", "webp", "gif")


def ensure_original(client, conn, fid, gid=None, force=False):
    """取这张图的**原图**（msget），落盘 data/media/<fid>.orig.<ext>。

    只给「点开大图」用：气泡继续吃 600px 缩略图那份缓存（快、省空间），
    开原图是点一次下一次，之后同样走本地文件。
    不写 media 表——那张表一条 fid 一行，留给缩略图，免得两套混在一起。
    """
    fid = str(fid)
    if not force:
        for p in sorted(media_dir().glob(f"{fid}.orig.*")):
            if p.suffix.lstrip(".").lower() in ORIG_EXTS and p.stat().st_size:
                return {"path": str(p), "ext": p.suffix.lstrip(".").lower(),
                        "bytes": p.stat().st_size}
    data = _download_original(client, fid)
    if not data:
        raise MediaError("原图下载失败")
    ext = _sniff_ext(data)
    out = media_dir() / f"{fid}.orig.{ext}"
    tmp = out.with_suffix(out.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(out)
    wh = _img_wh(data)
    print(f"[media] 原图 {fid} {_fmt_wh(wh)} {len(data)}B", file=sys.stderr)
    return {"path": str(out), "ext": ext, "bytes": len(data)}


def _fmt_wh(wh):
    return f"{wh[0]}×{wh[1]}" if wh else "未知"


def _fmt_ratio(r):
    return f"高宽比 {r}" if r else "未知比例"


def ensure_msget(client, conn, fid, gid=None, force=False):
    """按 mss fid 直接取原始文件（视频 mp4 / 文件 / 原图），落盘缓存。

    网页版播放视频、下载文件都是这个接口：/2/mss/msget?fid=&source=209678993
    扩展名从 meta_query 拿（视频会给 mp4、videosize 等）。
    """
    fid = str(fid)
    row = get_media(conn, fid)
    if row and row["path"] and not force and Path(row["path"]).exists():
        return {"path": row["path"], "ext": row["ext"], "bytes": row["bytes"],
                "ratio": row["ratio"]}

    ext = "bin"
    ratio = None
    try:
        meta = fetch_meta(client, fid, gid)
        ext = meta["ext"] or "bin"
        ratio = meta["ratio"]
    except MediaError:
        pass   # 视频 meta 里没有缩略图地址（fetch_meta 会报这个），扩展名后面按响应头兜底

    url = f"{MSGET_API}?source=209678993&fid={fid}"
    r = client.s.get(url, headers={"Referer": UA_REFERER}, timeout=120, stream=True)
    if r.status_code != 200:
        raise MediaError(f"msget HTTP {r.status_code}")
    ctype = (r.headers.get("content-type") or "").lower()
    if "video/mp4" in ctype:
        ext = "mp4"
    elif "jpeg" in ctype:
        ext = "jpg"
    elif "png" in ctype:
        ext = "png"
    elif "webp" in ctype:
        ext = "webp"
    elif "gif" in ctype:
        ext = "gif"

    out = media_dir() / f"{fid}.{ext}"
    tmp = out.with_suffix(out.suffix + ".part")
    total = 0
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(256 * 1024):
            if chunk:
                f.write(chunk)
                total += len(chunk)
    if not total:
        tmp.unlink(missing_ok=True)
        raise MediaError("msget 返回空内容")
    tmp.replace(out)
    upsert_media(conn, fid, gid=gid, ext=ext, size=total, ratio=ratio, path=str(out))
    return {"path": str(out), "ext": ext, "bytes": total, "ratio": ratio}


def ensure_remote_url(client, conn, url, key, referer=None):
    """下载一张直链图并缓存（动画表情在 wx*.sinaimg.cn，不是 mss fid 渠道）。"""
    key = str(key)
    row = get_media(conn, key)
    if row and row["path"] and Path(row["path"]).exists():
        return {"path": row["path"], "ext": row["ext"], "bytes": row["bytes"],
                "ratio": row["ratio"]}

    r = client.s.get(url, headers={"Referer": referer or UA_REFERER}, timeout=30)
    if r.status_code != 200 or not r.content:
        raise MediaError(f"直链图 HTTP {r.status_code}")
    ctype = (r.headers.get("content-type") or "").lower()
    ext = "jpg"
    for k, v in (("jpeg", "jpg"), ("png", "png"), ("webp", "webp"), ("gif", "gif")):
        if k in ctype:
            ext = v
            break
    # CDN 的 content-type 偶尔不准，按字节头再判一次
    head = r.content[:12]
    if head[:6] in (b"GIF87a", b"GIF89a"):
        ext = "gif"
    elif head[:8] == b"\x89PNG\r\n\x1a\n":
        ext = "png"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        ext = "webp"
    elif head[:2] == b"\xff\xd8":
        ext = "jpg"

    out = media_dir() / f"{key}.{ext}"
    tmp = out.with_suffix(out.suffix + ".part")
    tmp.write_bytes(r.content)
    tmp.replace(out)
    upsert_media(conn, key, gid=None, ext=ext, size=len(r.content), ratio=None,
                 path=str(out))
    return {"path": str(out), "ext": ext, "bytes": len(r.content), "ratio": None}


def fid_of(message_row):
    """从消息行的 fids 列取第一个 fid。"""
    keys = message_row.keys()
    raw = message_row["fids"] if "fids" in keys else None
    if not raw:
        return None
    import json
    try:
        arr = json.loads(raw) if isinstance(raw, str) else raw
        return str(arr[0]) if arr else None
    except Exception:
        return None
