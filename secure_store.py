# -*- coding: utf-8 -*-
"""登录凭证的本地加密存储（Windows DPAPI，用户级）。

为什么不用明文 cookies.json：SUB / SUBP 就是微博的会话票据，等于账号密码。
明文意味着任何能读这个文件的人（以及任何被拷走的备份、被误打包的分发版、
被云盘同步上去的目录）都能直接冒用身份。

这里换成 Windows 数据保护 API（DPAPI）：
- `CryptProtectData` 用「当前登录的 Windows 账户」派生密钥加密，
  密文拷到别的机器、别的账户下都解不开；
- 本机同一用户无需输任何密码即可解开，所以自动同步 / 开机自启不受影响。

防护边界（要清楚它防不了什么）：以同一用户身份运行、且主动调用 DPAPI 的
恶意程序仍能解开。要防这种情况必须再加一层用户主密码（键盘派生密钥），
那是另一种交互代价，当前不做。

文件格式：`b"WBD1" + DPAPI 密文`，密文内部是 UTF-8 的 JSON。
读到不带该魔数的文件时按明文 JSON 处理，用于兼容迁移旧 cookies.json。
"""

import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

MAGIC = b"WBD1"

# 附加熵：让别的程序即使在同一账户下调用 DPAPI，也不能直接解开我们的密文
# （它还得知道这串常量）。改这个值会导致旧密文解不开，属破坏性变更。
_ENTROPY = b"weibochat/credentials/v1"

_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


_crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB)]
_crypt32.CryptProtectData.restype = wintypes.BOOL

_crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR),
    ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
    wintypes.DWORD, ctypes.POINTER(_DATA_BLOB)]
_crypt32.CryptUnprotectData.restype = wintypes.BOOL

_kernel32.LocalFree.argtypes = [ctypes.c_void_p]
_kernel32.LocalFree.restype = ctypes.c_void_p


def _blob(data: bytes):
    """构造 DATA_BLOB；返回 (blob, 缓冲引用)。缓冲必须由调用方持有，否则会被回收。"""
    buf = (ctypes.c_ubyte * max(1, len(data))).from_buffer_copy(data or b"\x00")
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def _take(out: _DATA_BLOB) -> bytes:
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        if out.pbData:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(data: bytes) -> bytes:
    """用当前 Windows 账户的密钥加密。"""
    ent, _ent_buf = _blob(_ENTROPY)
    src, _src_buf = _blob(data)
    out = _DATA_BLOB()
    if not _crypt32.CryptProtectData(
            ctypes.byref(src), "weibochat", ctypes.byref(ent),
            None, None, 0, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "CryptProtectData 调用失败")
    return _take(out)


def unprotect(data: bytes) -> bytes:
    """解密；换了账户/机器会抛 OSError（DPAPI 解不开）。"""
    ent, _ent_buf = _blob(_ENTROPY)
    src, _src_buf = _blob(data)
    out = _DATA_BLOB()
    if not _crypt32.CryptUnprotectData(
            ctypes.byref(src), None, ctypes.byref(ent),
            None, None, 0, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData 调用失败")
    return _take(out)


# ---------- 文件级封装 ----------

def write_json(path: Path, obj) -> None:
    """加密并原子写入（先写 .tmp 再替换，避免半截文件）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = MAGIC + protect(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def read_json(path: Path):
    """读回 JSON；文件不存在返回 None。

    兼容两种历史格式：
    - `WBD1` 前缀 → DPAPI 密文；
    - 其余 → 当明文 JSON 解析（旧 cookies.json，或手工放进去的文件）。
    """
    path = Path(path)
    if not path.exists():
        return None
    raw = path.read_bytes()
    if raw.startswith(MAGIC):
        raw = unprotect(raw[len(MAGIC):])
    return json.loads(raw.decode("utf-8"))


def is_encrypted(path: Path) -> bool:
    """文件是否为 DPAPI 密文（用于迁移判断与自检）。"""
    path = Path(path)
    try:
        with path.open("rb") as f:
            return f.read(4) == MAGIC
    except OSError:
        return False
