# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=[],
    # icon.ico 既要嵌进 exe（=EXE 的 icon），也要作为文件带上：
    # 最小化到托盘时 tray.py 通过 resource_dir()/icon.ico 加载它
    datas=[('viewer', 'viewer'), ('certs', 'certs'), ('icon.ico', '.'),
           ('changelog.txt', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['playwright', 'setuptools', 'pip', 'tkinter'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='微博聊天',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    contents_directory='internal',   # 默认 _internal；去掉下划线，仅需改这里即可
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='微博聊天',
)
