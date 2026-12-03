#!/usr/bin/env python3
"""打包后的 .app 入口。

macOS 上从 Finder 双击启动的进程，tkinter 需要显式把进程提升为前台 App
才会显示窗口。PyObjC 在打包环境里不一定有，所以用两种方式兜底：
  1. 有 AppKit 就用 NSApplication
  2. 没有就用 ctypes 调一次 NSApplicationLoad
"""

import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
for c in (os.path.join(here, "..", "Resources", "src"),
          os.path.join(here, "src"),
          os.path.dirname(here)):
    c = os.path.abspath(c)
    if os.path.isdir(c) and c not in sys.path:
        sys.path.insert(0, c)

os.environ.setdefault("DOUYIN_HOME", os.path.expanduser("~/.douyin-insight"))


def _promote_to_foreground():
    """让进程成为常规前台 App。

    必须在 import tkinter 之前调用。macOS 从 Finder 启动的进程默认是
    accessory 策略，没有 Dock 图标也不接收激活事件，tk 建的窗口就成了
    看不见的鬼窗口 —— 这正是「进程在跑但没界面」的原因。
    """
    # 方式一：PyObjC（anaconda 通常自带）
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyRegular
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        app.finishLaunching()
        app.activateIgnoringOtherApps_(True)
        return "pyobjc"
    except Exception:
        pass

    # 方式二：ctypes 直接调 AppKit，没有 PyObjC 也能用
    try:
        import ctypes
        import ctypes.util
        path = ctypes.util.find_library("AppKit") or "/System/Library/Frameworks/AppKit.framework/AppKit"
        lib = ctypes.cdll.LoadLibrary(path)
        lib.NSApplicationLoad.restype = ctypes.c_bool
        lib.NSApplicationLoad()
        # [NSApplication sharedApplication]
        objc = ctypes.cdll.LoadLibrary(
            ctypes.util.find_library("objc") or "/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.objc_msgSend.restype = ctypes.c_void_p
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_void_p]

        cls = objc.objc_getClass(b"NSApplication")
        app = objc.objc_msgSend(cls, objc.sel_registerName(b"sharedApplication"))
        # ActivationPolicyRegular = 0
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_long]
        objc.objc_msgSend(app, objc.sel_registerName(b"setActivationPolicy:"), 0)
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_bool]
        objc.objc_msgSend(app, objc.sel_registerName(b"activateIgnoringOtherApps:"), True)
        return "objc"
    except Exception:
        pass
    return "none"


def _log(msg):
    """从 Finder 启动时没有终端，错误必须写到文件里才看得到。"""
    try:
        with open(os.path.expanduser("~/Library/Logs/douyin-insight.log"),
                  "a", encoding="utf-8") as f:
            import datetime
            f.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


if __name__ == "__main__":
    import traceback
    _log("=== 启动 ===")
    try:
        how = _promote_to_foreground()
        _log(f"前台激活完成（{how}）")
        import gui
        _log("gui 导入成功")
        gui.main()
        _log("正常退出")
    except Exception:
        _log("崩溃：\n" + traceback.format_exc())
        raise
