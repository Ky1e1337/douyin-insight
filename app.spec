#!/usr/bin/env python3
"""PyInstaller 打包 spec。

为什么用 pyinstaller 而不是手搓 bundle：
手搓的 .app 从 Finder 启动时，进程没有连上 window server，
tkinter 建了窗口但立刻退出（退出码 0，日志里什么都没留下）。
pyinstaller 会生成标准的 bundle 结构并处理好这些细节。
"""

import os
import sys

block_cipher = None
SRC = os.path.abspath("src")

# 图标按平台选：macOS 用 .icns，Windows 用 .ico
if sys.platform == "win32":
    ICON = "app/icon.ico" if os.path.exists("app/icon.ico") else None
    APP_NAME = "DouyinCollector"
else:
    ICON = "app/icon.icns" if os.path.exists("app/icon.icns") else None
    APP_NAME = "抖音聚合采集"

a = Analysis(
    [os.path.join(SRC, "gui.py")],
    pathex=[SRC],
    binaries=[],
    datas=[],
    hiddenimports=[
        "douyin_api", "login", "analyze", "llm",
        # browser_cookie / _aes 是在函数里延迟 import 的（为了不拖慢启动），
        # PyInstaller 静态分析看不到，必须显式声明。
        "browser_cookie", "_aes",
        "signature.abogus", "signature.sm3", "signature.websign",
        "wreq",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # anaconda 里体积巨大的科研库，本应用完全不用
        "numpy", "pandas", "scipy", "matplotlib", "PIL", "IPython",
        "jupyter", "notebook", "sqlalchemy", "arrow", "pyarrow",
        "torch", "tensorflow", "sklearn", "cv2", "PyQt5", "PyQt6",
        "PySide2", "PySide6", "tkinter.test",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # 关键：不要终端窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

if sys.platform != "win32":
    app = BUNDLE(
        coll,
        name="抖音聚合采集.app",
        icon=ICON,
        bundle_identifier="com.douyininsight.app",
        info_plist={
            "CFBundleName": "抖音聚合采集",
            "CFBundleDisplayName": "抖音聚合采集",
            "CFBundleShortVersionString": "1.0",
            "CFBundleVersion": "1.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "LSApplicationCategoryType": "public.app-category.productivity",
            # 关键：让 App 有自己的 window server 会话
            "NSPrincipalClass": "NSApplication",
        },
    )
