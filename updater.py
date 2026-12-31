"""独立更新器：等主程序退出 → 覆盖程序文件 → 重启主程序。

单独打包成 updater.exe（见 updater.spec），放在安装目录的 internal 下。
主程序收到「立即更新」后：下载 zip 到 temp/ → 启动本更新器 → 自己退出。
本更新器做三件事：

1. 把自己复制到系统临时目录再从副本运行（Windows 不能覆盖正在运行的 exe，
   也不能删除自己所在的目录；从副本运行后安装目录里的文件就都能改了）；
2. 轮询主程序 PID 直到退出（最多 60 秒）；
3. 解压 zip 覆盖安装目录，**只换程序文件，绝不动 data/、cookies.dat、temp/**，
   然后重新启动主程序。

全程写日志到 temp/updater.log（用 --log 传入），便于出问题后排查。
只用标准库，不依赖 requests / pywebview 等。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

# 解压时这些名字绝不能被覆盖/删除：本机数据与用户凭证
# 更新器自身在 internal/updater.exe，不在此列，因此会随新版本更新；
# 运行时它已从系统临时目录的副本启动，覆盖 internal 里的旧文件不受影响。
PRESERVE = {"data", "cookies.dat", "cookies.json", "temp"}
WAIT_TIMEOUT = 60          # 等主程序退出的秒数


def log(fp, msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}\n"
    try:
        fp.write(line)
        fp.flush()
    except Exception:
        pass


def pid_alive(pid):
    """Windows 下判断进程是否还活着：OpenProcess 拿不到句柄即已退出。"""
    if not pid or pid <= 0:
        return False
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
        if not h:
            return False
        ctypes.windll.kernel32.CloseHandle(h)
        return True
    except Exception:
        # 非 Windows 或 ctypes 失败：退化为 kill(pid, 0)
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False


def wait_exit(pid, fp, timeout=WAIT_TIMEOUT):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            log(fp, f"主程序 {pid} 已退出")
            return True
        time.sleep(0.3)
    log(fp, f"等待主程序 {pid} 退出超时，继续覆盖（可能失败）")
    return False


def self_copy(fp):
    """把自己复制到系统临时目录并返回副本路径。源码运行（.py）时无需复制。"""
    if not getattr(sys, "frozen", False):
        return None
    src = Path(sys.executable)
    dst = Path(tempfile.gettempdir()) / f"weibochat_updater_{os.getpid()}.exe"
    try:
        shutil.copy2(src, dst)
        log(fp, f"已复制更新器到 {dst}")
        return dst
    except Exception as e:
        log(fp, f"复制更新器失败（将原地运行）: {e}")
        return None


def safe_members(zf):
    """过滤 zip 里的危险路径（目录穿越 / 绝对路径 / 保留名）。"""
    out = []
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if not name or name.endswith("/"):
            continue
        parts = [p for p in name.split("/") if p not in ("", ".", "..")]
        if not parts or ".." in name.split("/") or name.startswith("/"):
            continue
        top = parts[0].lower()
        if top in PRESERVE:
            continue
        out.append((info, Path(*parts)))
    return out


def apply_zip(zip_path, app_dir, fp):
    """解压 zip 覆盖安装目录。返回 (是否成功, 解压根目录)。"""
    unpack = Path(tempfile.gettempdir()) / f"weibochat_unpack_{os.getpid()}"
    if unpack.exists():
        shutil.rmtree(unpack, ignore_errors=True)
    unpack.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            members = safe_members(zf)
            if not members:
                log(fp, "zip 内没有可更新的文件")
                return False, unpack
            for info, rel in members:
                dest = unpack / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
        log(fp, f"解压完成，共 {len(members)} 个文件")

        # 更新包可能是「安装目录直铺」或「带一层顶层文件夹」两种结构。
        # 找到包含主 exe 的那一层作为源根。
        src_root = unpack
        exes = list(unpack.glob("*.exe"))
        if not exes:
            subs = [d for d in unpack.iterdir() if d.is_dir()]
            if len(subs) == 1:
                src_root = subs[0]
        log(fp, f"源根目录 = {src_root}")

        copied = 0
        for path in sorted(src_root.rglob("*")):
            rel = path.relative_to(src_root)
            if rel.parts[0].lower() in PRESERVE:
                log(fp, f"跳过保留项 {rel}")
                continue
            dest = app_dir / rel
            if path.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(path, dest)
                    copied += 1
                except Exception as e:
                    log(fp, f"覆盖失败 {rel}: {e}")
                    return False, unpack
        log(fp, f"覆盖完成，共 {copied} 个文件")
        return True, unpack
    except Exception as e:
        log(fp, f"apply_zip 失败: {type(e).__name__}: {e}")
        return False, unpack


def find_exe(app_dir):
    """找主程序 exe：优先名字含『微博聊天』的，否则任意非 updater 的 exe。"""
    exes = [p for p in app_dir.glob("*.exe")
            if p.name.lower() != "updater.exe"]
    if not exes:
        return None
    for p in exes:
        if "微博聊天" in p.name or "weibochat" in p.name.lower():
            return p
    return exes[0]


def relaunch(app_dir, fp):
    exe = find_exe(app_dir)
    if not exe:
        log(fp, "找不到主程序 exe，无法重启")
        return False
    try:
        subprocess.Popen([str(exe)], cwd=str(app_dir), close_fds=True)
        log(fp, f"已重新启动 {exe}")
        return True
    except Exception as e:
        log(fp, f"重启失败: {e}")
        return False


def main():
    args = sys.argv[1:]
    if not args:
        return 2
    # 参数：--pid <pid> --zip <zip路径> --app <安装目录> --log <日志路径>
    opts = {}
    for i in range(0, len(args) - 1, 2):
        opts[args[i].lstrip("-")] = args[i + 1]

    try:
        pid = int(opts.get("pid", "0"))
    except ValueError:
        pid = 0
    zip_path = Path(opts.get("zip", ""))
    app_dir = Path(opts.get("app", "")) if opts.get("app") else Path(sys.executable).parent
    log_path = Path(opts.get("log", "")) if opts.get("log") else app_dir / "temp" / "updater.log"

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as fp:
        log(fp, "===== 更新器启动 =====")
        log(fp, f"pid={pid} zip={zip_path} app={app_dir}")
        if not zip_path.exists():
            log(fp, f"更新包不存在: {zip_path}")
            return 3

        # 从副本运行，才能覆盖安装目录里正在使用的 updater.exe 自身。
        # 副本进程带 --from-copy 标记，避免它再次复制自己造成无限递归。
        if "from-copy" not in opts:
            copy = self_copy(fp)
            if copy and copy.resolve() != Path(sys.executable).resolve():
                new_args = []
                for k, v in opts.items():
                    new_args += [f"--{k}", v]
                new_args += ["--from-copy", "1"]
                subprocess.Popen([str(copy)] + new_args, close_fds=True)
                log(fp, "已切换到副本进程，本进程退出")
                return 0

        wait_exit(pid, fp)
        ok, unpack = apply_zip(zip_path, app_dir, fp)
        if ok:
            relaunch(app_dir, fp)
        # 清理下载包与解压临时目录，失败时留着供排查
        if ok:
            try:
                zip_path.unlink(missing_ok=True)
            except Exception:
                pass
            shutil.rmtree(unpack, ignore_errors=True)
        log(fp, "===== 更新器结束 =====")
        return 0 if ok else 4


if __name__ == "__main__":
    sys.exit(main())
