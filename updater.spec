# -*- mode: python ; coding: utf-8 -*-
# 独立更新器：onefile，主程序退出后它还在运行，负责覆盖文件并重启。
# 只用标准库，无 datas / hiddenimports，产物很小。

import os
from PyInstaller.config import CONF

# 直接输出到主程序安装目录的 internal 下，让根目录只留主程序 exe。
# 注意：主程序打包（微博聊天.spec 的 COLLECT）会重建 dist/微博聊天/（含 internal），
# 因此打包顺序必须是「先主程序、后更新器」。
CONF['distpath'] = os.path.join('dist', '微博聊天', 'internal')


a = Analysis(
    ['updater.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['playwright', 'setuptools', 'pip', 'tkinter',
              'pywebview', 'pythonnet', 'clr'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='updater',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,          # 无控制台窗口，日志写 temp/updater.log
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)
