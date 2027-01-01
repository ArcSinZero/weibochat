"""本地运行日志：打包后 console=False 没有控制台，所有输出落到 data/app.log。

启动时在 app.py 调一次 setup_logging()：
- 用轮转文件（1MB × 3 份），避免长期运行撑爆磁盘；
- 把 sys.stdout / sys.stderr 重定向到日志，现有 print(..., flush=True) 自动入档，
  开发时仍能在控制台看到，无需逐处替换；
- 关键异常用 log.exception() 记录完整调用栈，便于异地排障。

隐私约定：只记 mid / 会话 ID / 错误码 / 耗时，不记 cookie、token 与聊天正文。
"""

import logging
from logging.handlers import RotatingFileHandler
import sys

from paths import data_dir

log = logging.getLogger("weibochat")


class _TeeStream:
    """把 print 的输出同时写进日志和原始流（原始流为 None 时只写日志）。"""

    def __init__(self, orig, level):
        self._orig = orig
        self._level = level

    def write(self, s):
        if isinstance(s, str) and s.strip():
            for line in s.rstrip("\r\n").splitlines():
                if line.strip():
                    log.log(self._level, line)
        if self._orig is not None:
            try:
                self._orig.write(s)
            except Exception:
                pass
        return len(s) if isinstance(s, str) else 0

    def flush(self):
        if self._orig is not None:
            try:
                self._orig.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    @property
    def encoding(self):
        return getattr(self._orig, "encoding", None) or "utf-8"


def setup_logging():
    """幂等初始化；只在程序入口调用一次。"""
    if getattr(log, "_wb_ready", False):
        return log
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / "app.log"
    handler = RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(threadName)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False

    sys.stdout = _TeeStream(sys.stdout, logging.INFO)
    sys.stderr = _TeeStream(sys.stderr, logging.ERROR)
    log._wb_ready = True
    return log
