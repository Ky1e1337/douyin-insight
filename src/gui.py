#!/usr/bin/env python3
"""抖音聚合采集 —— 桌面界面。

核心是**评论区获客**：按关键词搜索作品 → 采集评论 → 用评论关键词和 IP 属地
筛出有购买意向的人 → 导出 CSV（含昵称、主页链接、IP、评论内容）。

四个标签页：
  关键词获客 · 作品链接采集 · 主页作品 · 链接转换
"""

import asyncio
import csv
import os
import queue
import re
import sys

# Windows 打包后 stdout 可能不存在，且控制台默认不是 UTF-8。
# 统一在这里兜住，免得任何一处 print 中文就崩。
try:
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import douyin_api as api  # noqa: E402
import llm  # noqa: E402

HOME = os.path.expanduser("~/.douyin-insight")
COOKIE_PATH = os.path.join(HOME, "cookies.json")
OUT_DIR = os.path.join(HOME, "output")

UI_FONT = "TkDefaultFont"
MONO_FONT = "TkFixedFont"


def _pick_font(candidates):
    """挑一个系统里真实存在的字体。

    tkinter 遇到不存在的字体不会报错，只会静默回退到默认字体 —— 在 Windows 上
    就会变成难看的宋体。所以这里先问 tk 有哪些字体，按优先级挑第一个存在的。
    """
    try:
        import tkinter.font as tkfont
        available = {f.lower() for f in tkfont.families()}
    except Exception:  # noqa: BLE001
        available = set()
    for name in candidates:
        if name.lower() in available:
            return name
    return candidates[-1]      # 都没有就用最后一个兜底


# ── 设计系统 ────────────────────────────────────────────────
# 配色参考 rdbende/Sun-Valley-ttk-theme（MIT）的深色模式：
# 纯中性灰阶 + 一个明亮天蓝强调色。灰阶不带色相，强调色才跳得出来。
# 我之前那套带蓝调的灰让整个界面发闷。
BG = "#141414"          # 最底层
BG2 = "#1B1B1B"         # 卡片表面
BG3 = "#232323"         # 输入框 / 按钮
BG4 = "#2C2C2C"         # hover
BG5 = "#363636"         # pressed
BORDER = "#2A2A2A"      # 1px 描边
BORDER_HI = "#3A3A3A"   # 高亮描边
FG = "#FAFAFA"          # 主文字（Sun Valley 用的就是 #fafafa）
FG_DIM = "#A0A0A0"
FG_FAINT = "#666666"
ACCENT = "#4FA8E0"      # 明亮天蓝，Sun Valley 是 #57c8ff，我略压一点避免刺眼
ACCENT_HI = "#71C4F5"
ACCENT_DIM = "#1A3A4D"
OK = "#4CAF50"
WARN = "#D29922"
ERR = "#E5484D"
HERO_TOP = "#1B1B1B"
HERO_BOT = "#141414"

CYAN_DOT = "#25F4EE"        # 署名徽章的状态点

# 手型光标的名字各平台不一样。hand2 是 X11 的命名，macOS 的 Tk 上
# 只有 pointinghand 是稳定可用的；用错会静默回退成箭头。
CURSOR_POINT = "pointinghand" if sys.platform == "darwin" else "hand2"
HERO_TOP = "#1A2030"
HERO_BOT = "#0B0C10"


def load_env():
    path = os.path.join(HOME, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


load_env()


class Worker(threading.Thread):
    def __init__(self, msgq, coro_factory):
        super().__init__(daemon=True)
        self.msgq = msgq
        self.coro_factory = coro_factory

    def run(self):
        try:
            asyncio.run(self.coro_factory(self))
        except api.NotLoggedIn as e:
            self.msgq.put(("log", f"需要登录：{e}", "err"))
        except api.DouyinError as e:
            self.msgq.put(("log", f"抖音接口：{e}", "err"))
        except Exception as e:  # noqa: BLE001
            self.msgq.put(("log", f"出错：{type(e).__name__}: {e}", "err"))
        finally:
            self.msgq.put(("done", None, None))


# 构建标识：每次打包都带时间戳，用来确认用户跑的是不是最新版。
# 之前排查「改了代码但用户还是报旧错误」，就是因为旧进程还在内存里跑。
APP_VERSION = "1.4.3"
BUILD_STAMP = "2026-12-09 10:30"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"抖音聚合采集  ·  by Ky1e1337  ·  v{APP_VERSION}")
        self.geometry("1180x800")
        self.minsize(1000, 690)
        self.configure(bg=BG)

        self.msgq = queue.Queue()
        self._tweens = {}          # 进行中的动画，按 key 管理
        self.worker = None
        self._busy = False        # 工作线程是否在跑（比 is_alive 早生效、晚释放）
        self.results = []
        self._stop_flag = False
        self.cur_log = None

        # 字体按平台挑：macOS 用苹方，Windows 用微软雅黑
        global UI_FONT, MONO_FONT
        UI_FONT = _pick_font(["PingFang SC", "Microsoft YaHei UI",
                              "Microsoft YaHei", "Noto Sans CJK SC",
                              "Hiragino Sans GB", "Segoe UI", "TkDefaultFont"])
        MONO_FONT = _pick_font(["Menlo", "Consolas", "Cascadia Mono",
                                "DejaVu Sans Mono", "Courier New",
                                "TkFixedFont"])

        self._style()
        self._header()
        self._banner()
        self._tabs()
        self._statusbar()
        self.after(80, self._pump)

    # ---------- 外观 ----------
    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=BG3)

        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=FG)

        # ---- 标签栏：去掉默认的凸起框，用底部高亮线标记选中 ----
        st.configure("TNotebook", background=BG, borderwidth=0,
                     tabmargins=[20, 8, 20, 0])
        st.configure("TNotebook.Tab", background=BG, foreground=FG_DIM,
                     padding=[22, 11], borderwidth=0,
                     font=(UI_FONT, 12))
        st.map("TNotebook.Tab",
               background=[("selected", BG), ("active", BG)],
               foreground=[("selected", "#FFFFFF"), ("active", FG)],
               expand=[("selected", [0, 0, 0, 0])])

        # ---- 按钮 ----
        st.configure("TButton", background=BG3, foreground=FG,
                     borderwidth=0, padding=[15, 9], font=(UI_FONT, 11))
        st.map("TButton",
               background=[("active", BG4), ("pressed", BG4)],
               foreground=[("active", "#FFFFFF")])

        # 主行动按钮
        st.configure("Go.TButton", background=ACCENT, foreground="#FFFFFF",
                     font=(UI_FONT, 12, "bold"), padding=[22, 10],
                     borderwidth=0)
        st.map("Go.TButton",
               background=[("active", ACCENT_HI), ("pressed", ACCENT)],
               foreground=[("disabled", "#8FA8CC")])

        st.configure("Stop.TButton", background="#3A1F22", foreground="#FF8B8B",
                     font=(UI_FONT, 11), padding=[16, 10], borderwidth=0)
        st.map("Stop.TButton",
               background=[("active", "#4A272B")],
               foreground=[("disabled", "#7A5A5C")])

        # 幽灵按钮：只描边，不填充
        st.configure("Ghost.TButton", background=HERO_TOP, foreground=FG_DIM,
                     font=(UI_FONT, 11), padding=[14, 7], borderwidth=1,
                     relief="solid", bordercolor=BORDER)
        st.map("Ghost.TButton",
               background=[("active", BG3)],
               foreground=[("active", FG)],
               bordercolor=[("active", BORDER_HI)])

        # ---- 输入 ----
        st.configure("TEntry", fieldbackground=BG3, foreground=FG,
                     insertcolor=ACCENT_HI, borderwidth=1, relief="solid",
                     bordercolor=BORDER, padding=8,
                     lightcolor=BG3, darkcolor=BG3)
        st.map("TEntry",
               bordercolor=[("focus", ACCENT)],
               lightcolor=[("focus", BG3)],
               darkcolor=[("focus", BG3)])

        st.configure("TCombobox", fieldbackground=BG3, foreground=FG,
                     background=BG3, borderwidth=1, relief="solid",
                     bordercolor=BORDER, padding=7, arrowcolor=FG_DIM,
                     lightcolor=BG3, darkcolor=BG3)
        st.map("TCombobox",
               fieldbackground=[("readonly", BG3), ("!disabled", BG3)],
               foreground=[("readonly", FG), ("!disabled", FG)],
               selectbackground=[("readonly", BG3)],
               selectforeground=[("readonly", FG)],
               bordercolor=[("focus", ACCENT), ("active", BORDER_HI)])
        self.option_add("*TCombobox*Listbox.background", BG3)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
        self.option_add("*TCombobox*Listbox.borderWidth", 0)

        # ---- 表格 ----
        st.configure("Treeview", background=BG2, fieldbackground=BG2,
                     foreground=FG, rowheight=32, borderwidth=0,
                     font=(UI_FONT, 11), relief="flat")
        st.configure("Treeview.Heading", background=BG2, foreground=FG_FAINT,
                     borderwidth=0, font=(UI_FONT, 10, "bold"),
                     padding=[10, 10], relief="flat")
        st.map("Treeview.Heading",
               background=[("active", BG3)],
               foreground=[("active", FG_DIM)])
        st.map("Treeview",
               background=[("selected", ACCENT_DIM)],
               foreground=[("selected", "#FFFFFF")])
        # 斑马纹 + 悬停高亮靠 tag 实现，见 _tree()

        st.configure("TProgressbar", background=ACCENT, troughcolor=BG3,
                     borderwidth=0, thickness=3)

        # ---- 滚动条：细、无框 ----
        st.configure("Vertical.TScrollbar", background=BG4,
                     troughcolor=BG, borderwidth=0, arrowsize=0,
                     width=8, relief="flat")
        st.map("Vertical.TScrollbar", background=[("active", BORDER_HI)])

    # ---------- 圆角控件 ----------
    def _rr(self, cv, x1, y1, x2, y2, r, **kw):
        """在 Canvas 上画圆角矩形。

        踩过的坑：用 8 个点 + smooth=True 让 Tk 做样条插值，会出现
        曲线过冲 —— 角上鼓出来、边上凹进去，放大看就是毛刺。
        改成沿圆弧逐点采样，生成真实的多边形轮廓，形状完全可控。
        """
        import math
        r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
        steps = 8          # 每个角的分段数，8 段在 Retina 下已看不出折线

        def arc(cx, cy, a0, a1):
            pts = []
            for i in range(steps + 1):
                a = a0 + (a1 - a0) * i / steps
                pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
            return pts

        pts = []
        pts += arc(x2 - r, y1 + r, -math.pi / 2, 0)          # 右上
        pts += arc(x2 - r, y2 - r, 0, math.pi / 2)           # 右下
        pts += arc(x1 + r, y2 - r, math.pi / 2, math.pi)     # 左下
        pts += arc(x1 + r, y1 + r, math.pi, 3 * math.pi / 2)  # 左上

        flat = [c for p in pts for c in p]
        return cv.create_polygon(flat, smooth=False, **kw)

    def _round_button(self, parent, text="", command=None, *,
                      kind="ghost", style=None, width=None, height=34,
                      font_size=11, radius=7, **kw):
        """圆角按钮。

        kind:
          primary —— 天蓝填充，白字。用于页面主行动。
          ghost   —— 深灰填充 + 淡描边。用于次要操作。
          danger  —— 暗红填充。用于停止。

        ttk.Button 在 clam 主题下永远是直角凸起块，怎么调样式都像
        2005 年的软件。要圆角只能自己用 Canvas 画。
        """
        # 兼容 ttk 的 style 参数，方便批量替换
        if style:
            if "Go." in style:
                kind = "primary"
            elif "Stop." in style:
                kind = "danger"
            elif "Ghost." in style:
                kind = "ghost"
        if kw.get("state") == "disabled":
            pass    # 下面用 configure 处理

        palette = {
            "primary": dict(fill=ACCENT, fill_hi=ACCENT_HI,
                            fill_down="#3D8BBF", fg="#FFFFFF",
                            edge="", fg_dis="#8AAFC4"),
            "ghost": dict(fill=BG3, fill_hi=BG4, fill_down=BG5,
                          fg=FG, edge=BORDER, fg_dis=FG_FAINT),
            "danger": dict(fill="#3A1E20", fill_hi="#4A2628",
                           fill_down="#2E1719", fg="#FF9A9A",
                           edge="#5A2C2E", fg_dis="#7A5555"),
        }[kind]

        # 宽度按文字量，不写死
        f = tkfont.Font(font=(UI_FONT, font_size,
                              "bold" if kind == "primary" else "normal"))
        w = width or (f.measure(text) + 38)
        h = height

        cv = tk.Canvas(parent, width=w, height=h, bg=parent.cget("bg"),
                       highlightthickness=0, bd=0, cursor=CURSOR_POINT)
        state = {"over": False, "down": False, "enabled": True}

        def draw():
            cv.delete("all")
            if not state["enabled"]:
                fill, edge, fg = BG3, BORDER, palette["fg_dis"]
            elif state["down"]:
                fill, edge = palette["fill_down"], palette.get("edge") or ""
                fg = palette["fg"]
            elif state["over"]:
                fill, edge = palette["fill_hi"], palette.get("edge") or ""
                fg = palette["fg"]
            else:
                fill, edge = palette["fill"], palette.get("edge") or ""
                fg = palette["fg"]

            self._rr(cv, 0.5, 0.5, w - 0.5, h - 0.5, radius,
                     fill=fill, outline=edge if edge else fill,
                     width=1 if edge else 0)
            cv.create_text(w / 2, h / 2, text=text,
                           font=(UI_FONT, font_size,
                                 "bold" if kind == "primary" else "normal"),
                           fill=fg)

        def on_enter(_e):
            state["over"] = True
            state["down"] = False
            draw()

        def on_leave(_e):
            state["over"] = False
            state["down"] = False
            draw()

        def on_press(_e):
            if state["enabled"]:
                state["down"] = True
                draw()

        def on_release(_e):
            if state["down"] and state["enabled"]:
                state["down"] = False
                draw()
                command()

        for ev, fn in (("<Enter>", on_enter), ("<Leave>", on_leave),
                       ("<ButtonPress-1>", on_press),
                       ("<ButtonRelease-1>", on_release)):
            cv.bind(ev, fn)

        def configure(**kw):
            if "state" in kw:
                state["enabled"] = (kw["state"] != "disabled")
                cv.config(cursor=CURSOR_POINT if state["enabled"] else "arrow")
            if "text" in kw:
                nonlocal w
                f2 = tkfont.Font(font=(UI_FONT, font_size))
                new_w = f2.measure(kw["text"]) + 38
                if width is None and abs(new_w - w) > 4:
                    w = new_w
                    cv.config(width=w)
                cv.delete("all")
                # 重画时用新文字
                cv.create_text(w / 2, h / 2, text=kw["text"],
                               font=(UI_FONT, font_size,
                                     "bold" if kind == "primary" else "normal"),
                               fill=palette["fg"])
            draw()

        cv.configure = configure
        cv.config = configure
        draw()
        return cv

    def _round_entry(self, parent, *, width=None, height=36, radius=7,
                     font_size=12, placeholder=""):
        """圆角输入框。

        ttk.Entry 改不了圆角，用 Canvas 画背景 + 内嵌一个无边框 Entry。
        Entry 放在 Canvas 内部并用 place 定位，视觉上就成了"带圆角底的输入框"。
        """
        holder = tk.Frame(parent, bg=parent.cget("bg"))
        state = {"focus": False, "over": False}

        cv = tk.Canvas(holder, height=height, bg=parent.cget("bg"),
                       highlightthickness=0, bd=0)
        if width:
            # 传进来的是字符数，换算成像素
            px = tkfont.Font(font=(UI_FONT, font_size)).measure("0") * width
            cv.config(width=max(60, px + 24))
            cv.pack()
        else:
            # 不指定宽度时必须 fill=x，否则 Canvas 会缩成 1px
            cv.pack(fill="x", expand=True)

        entry = tk.Entry(cv, bd=0, relief="flat", bg=BG3, fg=FG,
                         insertbackground=ACCENT_HI,
                         font=(UI_FONT, font_size),
                         highlightthickness=0,
                         selectbackground=ACCENT_DIM,
                         selectforeground="#FFFFFF")
        cv.entry = entry           # 方便外部取用

        def redraw(_e=None):
            w = cv.winfo_width()
            h = height
            if w < 10:      # 还没布局，等下一轮
                self.after(30, redraw)
                return
            cv.delete("bg")
            if state["focus"]:
                fill, edge, ew = BG3, ACCENT, 2
            elif state["over"]:
                fill, edge, ew = BG3, BORDER_HI, 1
            else:
                fill, edge, ew = BG3, BORDER, 1
            self._rr(cv, 1, 1, w - 1, h - 1, radius,
                     fill=fill, outline=edge, width=ew, tags="bg")
            cv.tag_lower("bg")

        def on_focus(_e):
            state["focus"] = True
            redraw()

        def on_blur(_e):
            state["focus"] = False
            redraw()

        def on_enter(_e):
            state["over"] = True
            redraw()

        def on_leave(_e):
            state["over"] = False
            redraw()

        cv.bind("<Configure>", redraw)
        entry.bind("<FocusIn>", on_focus)
        entry.bind("<FocusOut>", on_blur)
        cv.bind("<Enter>", on_enter)
        cv.bind("<Leave>", on_leave)
        cv.bind("<Button-1>", lambda e: entry.focus_set())

        # Entry 嵌进 Canvas：左右各留 12px 给圆角，垂直居中
        # relwidth=1.0 之后再减 width 在 Tk 里不是"减掉像素"，
        # 而是与 relwidth 冲突，右端会溢出。改成纯相对宽度。
        entry.place(x=12, y=(height - (font_size + 10)) // 2,
                    relwidth=0.94, width=-12, height=font_size + 10)
        redraw()
        self.after(80, redraw)

        # 代理常用方法，让它能当 Entry 用
        holder.get = entry.get
        holder.delete = entry.delete
        holder.insert = entry.insert
        holder.bind = entry.bind
        holder.focus_set = entry.focus_set
        holder.entry = entry
        holder.config = holder.configure
        return holder

    def _bordered(self, parent, *, bg=None, pad=1):
        """1px 描边的容器。

        tk.Frame 的边框画不了自定义颜色，只能套一层：外层用描边色，
        内层用表面色，中间留 1px。这是 tkinter 里做细边框的标准办法。
        """
        outer = tk.Frame(parent, bg=BORDER)
        inner = tk.Frame(outer, bg=bg or BG2)
        inner.pack(fill="both", expand=True, padx=pad, pady=pad)
        return outer, inner

    def _hex_rgb(self, h):
        h = h.lstrip("#")
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

    def _draw_hero(self, canvas, w, h):
        """画顶部渐变 + 底部发光线。

        tkinter 没有渐变，只能逐行画 1px 线。行数等于高度，几百次
        canvas.create_line 对 60ms 级的重绘完全够用。
        """
        canvas.delete("all")
        top = self._hex_rgb(HERO_TOP)
        bot = self._hex_rgb(HERO_BOT)
        for y in range(h):
            t = y / max(1, h - 1)
            # 用二次曲线让上半部分亮得更久，模拟顶部环境光
            tt = 1 - (1 - t) ** 1.7
            c = tuple(int(top[i] + (bot[i] - top[i]) * tt) for i in range(3))
            canvas.create_line(0, y, w, y,
                               fill="#%02x%02x%02x" % c)

        # 顶部 1px 高光：模拟光从上方打下来
        hl = self._hex_rgb("#3A4560")
        canvas.create_line(0, 0, w, 0,
                           fill="#%02x%02x%02x" % hl)

        # 底部发光线：中间亮、两端淡出
        seg = 24
        for i in range(seg):
            x0 = w * i / seg
            x1 = w * (i + 1) / seg
            mid = abs((i + 0.5) / seg - 0.5) * 2      # 0=中间 1=两端
            alpha = max(0.0, 1 - mid * 1.35)
            if alpha <= 0:
                continue
            base = self._hex_rgb(ACCENT)
            floor = self._hex_rgb(HERO_BOT)
            c = tuple(int(floor[j] + (base[j] - floor[j]) * alpha * 0.55)
                      for j in range(3))
            canvas.create_line(x0, h - 1, x1, h - 1,
                               fill="#%02x%02x%02x" % c, width=1)

    def _header(self):
        """顶部栏。

        一开始想用 Canvas 画渐变，但 tkinter 里控件一旦叠在 Canvas 上
        就会把渐变挡住，inner Frame 的纯色背景会露出来，色块错位。
        改成纯色 + 两条 1px 光效线：
          - 顶部 1px 高光，模拟环境光
          - 底部 1px 发光线，中间亮两端淡出
        层次感够了，而且不会有渲染错位。
        """
        HERO_H = 80
        hero = tk.Frame(self, bg=HERO_TOP, height=HERO_H)
        hero.pack(fill="x", side="top")
        hero.pack_propagate(False)

        # 顶部 1px 高光
        tk.Frame(hero, bg="#2A3344", height=1).pack(fill="x", side="top")

        body = tk.Frame(hero, bg=HERO_TOP)
        body.pack(fill="both", expand=True)

        # 左侧：标题 + 作者胶囊 + 登录状态
        left = tk.Frame(body, bg=HERO_TOP)
        left.pack(side="left", padx=24)

        self._logo(left, size=40)

        tk.Label(left, text="抖音聚合采集", bg=HERO_TOP, fg="#FFFFFF",
                 font=(UI_FONT, 19, "bold")).pack(side="left")

        # 署名徽章：用 Canvas 画，才能做出渐变、圆角和 hover 发光。
        # Label 做不出圆角，Frame 套 Frame 只能做直角。
        self._author_badge(left)



        self.cookie_lbl = tk.Label(left, text="", bg=HERO_TOP, fg=FG_DIM,
                                   font=(UI_FONT, 10))
        self.cookie_lbl.pack(side="left", padx=(12, 0))

        # 右侧：幽灵按钮
        right = tk.Frame(body, bg=HERO_TOP)
        right.pack(side="right", padx=24)
        for text, cmd in (("输出目录", self._open_output),
                          ("设置登录", self._open_login)):
            self._round_button(right, text=text, style="Ghost.TButton",
                       command=cmd).pack(side="right", padx=(8, 0))

        # 版本常驻显示。排查「改了代码但界面还是老行为」时，
        # 看一眼这里就知道跑的是不是最新构建。
        self.ver_lbl = tk.Label(
            right, text=f"v{APP_VERSION} · {BUILD_STAMP}",
            bg=HERO_TOP, fg=FG_DIM, font=(UI_FONT, 9))
        self.ver_lbl.pack(side="right", padx=(0, 14))

        # 底部发光线：用 Canvas 画，中间亮两端淡出
        glow = tk.Canvas(hero, height=1, bg=BG, highlightthickness=0, bd=0)
        glow.pack(fill="x", side="bottom")

        def draw_glow(_e=None):
            w = glow.winfo_width() or 1
            glow.delete("all")
            seg = 30
            base = self._hex_rgb(ACCENT)
            floor = self._hex_rgb(HERO_BOT)
            for i in range(seg):
                x0, x1 = w * i / seg, w * (i + 1) / seg
                mid = abs((i + 0.5) / seg - 0.5) * 2
                a = max(0.0, 1 - mid * 1.4) * 0.7
                c = tuple(int(floor[j] + (base[j] - floor[j]) * a)
                          for j in range(3))
                glow.create_line(x0, 0, x1 + 1, 0,
                                 fill="#%02x%02x%02x" % c)

        glow.bind("<Configure>", draw_glow)
        self.after(60, draw_glow)

        self._refresh_cookie()

    # ---------- 动画基础 ----------
    def _tween(self, key, start, end, ms, on_step, ease=None, on_done=None):
        """通用补间动画。

        tkinter 没有动画系统，只能靠 after() 反复调用自己。
        这里抽一个极小的缓动器：按 16ms 一帧推进，用 ease 曲线映射进度。
        所有动画共用一套，避免每处都写一遍 after 循环。
        """
        # 同一个 key 的旧动画先停掉，防止叠加
        old = self._tweens.get(key)
        if old:
            try:
                self.after_cancel(old)
            except (tk.TclError, ValueError):
                pass

        steps = max(1, ms // 16)
        i = {"n": 0}

        def ease_out(t):
            # easeOutCubic：起步快、收尾慢，观感最自然
            return 1 - (1 - t) ** 3

        def tick():
            n = i["n"]
            t = n / steps
            e = (ease or ease_out)(min(1.0, t))
            val = start + (end - start) * e
            try:
                on_step(val)
            except tk.TclError:
                return                      # 控件已销毁
            if n >= steps:
                self._tweens.pop(key, None)
                if on_done:
                    on_done()
                return
            i["n"] += 1
            self._tweens[key] = self.after(16, tick)

        tick()

    def _pulse(self, key, widget, color_from, color_to, ms=420):
        """颜色呼吸一次：用于按钮按下、状态变化这类瞬时反馈。"""
        def setc(c):
            widget.config(fg="%s" % c) if isinstance(c, str) else None
        # 简化：整型插值不做，直接两段式（去 -> 回）
        try:
            widget.config(fg=color_to)
        except tk.TclError:
            return
        self.after(ms, lambda: self._safe_fg(widget, color_from))

    def _safe_fg(self, widget, color):
        try:
            widget.config(fg=color)
        except tk.TclError:
            pass

    def _fade_in_text(self, widget, text, tag, ms=260):
        """把文本逐段插入，做出"正在生成"的观感。"""
        lines = text.splitlines()
        step = max(1, ms // max(1, len(lines)))

        def push(i=0):
            if i >= len(lines):
                return
            try:
                widget.insert("end", lines[i] + "\n", tag)
                widget.see("end")
            except tk.TclError:
                return
            self.after(step, lambda: push(i + 1))

        push()

    def _logo(self, parent, size=34):
        """应用 logo：圆角深底 + 抖音音符 + 上升折线。

        渲染策略：直接在目标尺寸上逐像素算，每个像素内部做 6x6 超采样
        再平均。这样得到的是真正的抗锯齿 —— 之前先用 4 倍大图再
        PhotoImage.subsample() 缩小，那是最近邻取样，圆形和弧线全变方块。
        """
        import base64
        import math
        import struct
        import zlib

        S = size
        simple = S < 56      # 小尺寸砍掉背景纹样
        r = S * 0.26
        SS = 6               # 每像素的子采样数

        top = self._hex_rgb("#2A3242")
        bot = self._hex_rgb("#171B22")
        cyan = (37, 244, 238)
        pink = (254, 44, 85)
        trend_c = (62, 201, 196)

        # ---- 几何参数（和目标尺寸同比例）----
        # 音符放大到占 ~60%，折线压到底部做点缀 ——
        # 34px 下三个元素平分画面会糊成一团，必须有主次。
        cx, cy = S * 0.50, S * 0.44
        stem_w = S * 0.125
        sx = cx - S * 0.048
        sy_top = cy - S * 0.215
        sy_bot = cy + S * 0.100
        dot_r = S * 0.098

        # 音符旗：圆心在杆顶正下方，取 25°..90° 的细弧
        fr = S * 0.115
        fcx, fcy = sx, sy_top + fr
        fth = S * 0.032

        # 折线：从音符底部向右上
        trend = [(S * 0.245, S * 0.845), (S * 0.415, S * 0.788),
                 (S * 0.565, S * 0.808), (S * 0.720, S * 0.742)]
        t_lw = S * 0.032

        def rounded(x, y):
            qx = abs(x - S / 2) - (S / 2 - r)
            qy = abs(y - S / 2) - (S / 2 - r)
            ox, oy = max(qx, 0.0), max(qy, 0.0)
            inside = min(max(qx, qy), 0.0)
            d = (ox * ox + oy * oy) ** 0.5 + inside - r
            return max(0.0, min(1.0, 0.5 - d))

        def seg_dist(px, py, x1, y1, x2, y2):
            dx, dy = x2 - x1, y2 - y1
            L2 = dx * dx + dy * dy
            if L2 == 0:
                return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
            t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L2))
            qx, qy = x1 + t * dx, y1 + t * dy
            return ((px - qx) ** 2 + (py - qy) ** 2) ** 0.5

        def sample(x, y):
            """返回 (r,g,b,a)，坐标是子像素。"""
            a = rounded(x, y)
            if a <= 0:
                return (0, 0, 0, 0)

            t = y / max(1, S - 1)
            col = self._lerp_rgb(top, bot, t)

            # 音符主杆
            if abs(x - sx) <= stem_w / 2 and sy_top <= y <= sy_bot:
                k = (y - sy_top) / max(1e-6, sy_bot - sy_top)
                col = self._lerp_rgb((255, 255, 255), cyan, k)
                return col + (int(a * 255),)

            # 底部圆
            if (x - sx) ** 2 + (y - sy_bot) ** 2 <= dot_r ** 2:
                return cyan + (int(a * 255),)

            # 音符旗
            d = ((x - fcx) ** 2 + (y - fcy) ** 2) ** 0.5
            ang = math.degrees(math.atan2(-(y - fcy), x - fcx)) % 360
            if abs(d - fr) <= fth and 25 <= ang <= 90:
                return pink + (int(a * 255),)

            # 折线：只在够大的尺寸上画。
            # 40px 下 1.3px 宽的线会被抗锯齿糊成一条方块带，
            # 反而毁掉整体观感。图标设计的惯例是小尺寸砍细节。
            if not simple:
                for (x1, y1), (x2, y2) in zip(trend, trend[1:]):
                    if seg_dist(x, y, x1, y1, x2, y2) <= t_lw / 2:
                        return trend_c + (int(a * 255),)
                for px_, py_ in trend:
                    if (x - px_) ** 2 + (y - py_) ** 2 <= (t_lw * 0.8) ** 2:
                        return trend_c + (int(a * 255),)

            return col + (int(a * 255),)

        # ---- 逐像素渲染 ----
        buf = bytearray()
        for py in range(S):
            buf.append(0)
            for px in range(S):
                rr = gg = bb = aa = 0
                for syi in range(SS):
                    for sxi in range(SS):
                        fx = px + (sxi + 0.5) / SS
                        fy = py + (syi + 0.5) / SS
                        cr, cg, cb, ca = sample(fx, fy)
                        # 预乘 alpha 再累加，避免边缘发黑
                        rr += cr * ca
                        gg += cg * ca
                        bb += cb * ca
                        aa += ca
                if aa == 0:
                    buf.extend((0, 0, 0, 0))
                else:
                    n = SS * SS
                    buf.extend((rr // aa, gg // aa, bb // aa, aa // n))

        def chunk(tag, data):
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        png = b"\x89PNG\r\n\x1a\n"
        png += chunk(b"IHDR", struct.pack(">IIBBBBB", S, S, 8, 6, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(bytes(buf), 9))
        png += chunk(b"IEND", b"")

        img = tk.PhotoImage(data=base64.b64encode(png).decode())

        cv = tk.Canvas(parent, width=S, height=S,
                       bg=parent.cget("bg"), highlightthickness=0, bd=0)
        cv.pack(side="left", padx=(0, 12))
        cv.create_image(0, 0, anchor="nw", image=img)
        cv.image = img        # 防止被 GC
        return cv

    def _lerp_rgb(self, a, b, t):
        t = max(0.0, min(1.0, t))
        return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

    def _author_badge(self, parent):
        """作者徽章：圆角胶囊 + 渐变底 + 描边 + hover 高亮。

        结构：[●] by Ky1e1337 [↗]

        光标说明：Canvas 自己的 cursor 会被内部 item 覆盖 —— 鼠标移到
        任一 item 上时，如果不给 item 单独指定，光标会回退成箭头。
        所以每个 item 都要带 cursor，且用平台对应的名字：
        macOS 认 pointinghand（手型指向），X11 的 hand2 在 mac 上会
        显示成"抓取手掌"，语义不对。
        """
        H = 30
        pad_x = 13
        probe = tk.Label(parent, text="by Ky1e1337", font=(UI_FONT, 11))
        probe.update_idletasks()
        text_w = probe.winfo_reqwidth()
        probe.destroy()
        W = text_w + pad_x * 2 + 18 + 16

        cv = tk.Canvas(parent, width=W, height=H, bg=HERO_TOP,
                       highlightthickness=0, bd=0, cursor=CURSOR_POINT)
        cv.pack(side="left", padx=(16, 0), pady=2)
        self.author_canvas = cv

        # hover 状态由事件维护，draw 只读它。
        # 之前是事件里直接传参，结果启动动画的回调会把 hover 状态覆盖掉，
        # 鼠标明明停在徽章上却熄灭了。
        state = {"hover": False, "flash": False}

        def round_rect(x1, y1, x2, y2, r, **kw):
            pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
                   x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
                   x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
            return cv.create_polygon(pts, smooth=True, **kw)

        def draw():
            hover = state["hover"]
            flash = state["flash"]
            lit = hover or flash
            cv.delete("all")

            top = self._hex_rgb("#1E2A44" if lit else "#161C2A")
            bot = self._hex_rgb("#141926" if lit else "#10141E")
            # 渐变用 rectangle 而不是 line —— Tk 的 line item 不支持
            # cursor 选项，鼠标压在线上时光标会回退成箭头。
            for i in range(H - 2):
                t = i / max(1, H - 3)
                c = tuple(int(top[j] + (bot[j] - top[j]) * t)
                          for j in range(3))
                cv.create_rectangle(1, 1 + i, W - 1, 2 + i,
                                    fill="#%02x%02x%02x" % c, outline="")

            edge = "#3A5FA8" if lit else "#2A3550"
            round_rect(1, 1, W - 1, H - 1, (H - 2) / 2,
                       outline=edge, fill="", width=1)

            cx, cy = pad_x + 3, H / 2
            cv.create_oval(cx - 6, cy - 6, cx + 6, cy + 6,
                           fill="", outline="#1B3A3A", width=1)
            cv.create_oval(cx - 3.5, cy - 3.5, cx + 3.5, cy + 3.5,
                           fill=CYAN_DOT, outline="")

            tx = pad_x + 14
            cv.create_text(tx, cy, text="by", anchor="w",
                           font=(UI_FONT, 10),
                           fill=FG_DIM if lit else FG_FAINT)
            cv.create_text(tx + 19, cy, text="Ky1e1337", anchor="w",
                           font=(UI_FONT, 12, "bold"),
                           fill="#FFFFFF")

            ax = W - pad_x - 2
            cv.create_text(ax, cy, text="↗", anchor="e",
                           font=(UI_FONT, 11),
                           fill=ACCENT_HI if lit else "#4A5875")

        def on_enter(_e):
            state["hover"] = True
            draw()

        def on_leave(_e):
            state["hover"] = False
            draw()

        def blink(n=2):
            """入场时闪两下。只改 flash 标志，不动 hover，不会互相打架。"""
            if n <= 0:
                state["flash"] = False
                draw()
                return
            state["flash"] = True
            draw()
            self.after(110, lambda: (state.update(flash=False), draw(),
                                     self.after(110, lambda: blink(n - 1))))

        cv.bind("<Enter>", on_enter)
        cv.bind("<Leave>", on_leave)
        cv.bind("<Button-1>", self._open_author)

        draw()
        self.after(700, lambda: blink(2))

    def _banner(self):
        """进度横幅。

        用一条横贯窗口的细条 + 中间文字，比原来的大色块克制。
        默认不显示，有任务时才 pack 出来。
        """
        self.banner = tk.Frame(self, bg=ACCENT_DIM, height=0)
        self.banner_lbl = tk.Label(self.banner, text="", bg=ACCENT_DIM,
                                   fg=ACCENT_HI, anchor="w",
                                   font=(UI_FONT, 11))
        self.banner_lbl.pack(side="left", padx=20, pady=6)
        self.banner_shown = False

    def _show_banner(self, text, pct=""):
        self.banner_lbl.config(text=f"{text}　　{pct}" if pct else text)
        if not self.banner_shown:
            self.banner.pack(fill="x", side="top")
            self.banner_shown = True
            # 从 0 高度展开，视觉上是"滑出来"
            self._tween("banner_h", 0, 30, 180,
                        lambda v: self.banner.config(height=max(0, int(v))),
                        ease=lambda t: 1 - (1 - t) ** 3)
        if hasattr(self, "status"):
            self.status.config(text=text, fg=FG_DIM)

    def _hide_banner(self):
        if getattr(self, "banner_shown", False):
            def collapse(v):
                self.banner.config(height=max(0, int(v)))

            def done():
                self.banner.pack_forget()
                self.banner_shown = False

            self._tween("banner_h", 30, 0, 140, collapse, on_done=done)

    def _open_author(self, _event=None):
        import webbrowser
        webbrowser.open("https://github.com/Ky1e1337")

    def _refresh_cookie(self):
        if not os.path.exists(COOKIE_PATH):
            self.cookie_lbl.config(text="● 未登录", fg=ERR)
            return
        try:
            _, items = api.load_cookies(COOKIE_PATH)
        except Exception:  # noqa: BLE001
            self.cookie_lbl.config(text="● cookie 损坏", fg=ERR)
            return
        if api.cookie_has_login(items):
            self.cookie_lbl.config(text="● 已登录", fg=OK)
        else:
            self.cookie_lbl.config(text="● 未登录", fg=WARN)

    def _tabs(self):
        names = ["关键词获客", "作品链接采集", "主页作品", "爆款拆解", "链接转换"]

        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", side="top", padx=20, pady=(14, 0))

        holder = tk.Frame(self, bg=BG)
        holder.pack(fill="both", expand=True, padx=18, pady=(0, 8))

        pages = [self._tab_lead(), self._tab_links(), self._tab_user(),
                 self._tab_ai(), self._tab_convert()]
        for pg in pages:
            pg.pack_forget()

        labels, cells = [], []
        state = {"i": -1}

        # 基线 + 滑动指示条
        rail = tk.Frame(self, bg=BORDER, height=2)
        rail.pack(fill="x", padx=20)
        indicator = tk.Frame(rail, bg=ACCENT, height=2)

        def place(x, w):
            try:
                indicator.place(x=int(x), y=0, width=max(1, int(w)), height=2)
            except tk.TclError:
                pass

        def select(i, animate=True):
            if i == state["i"]:
                return
            if state["i"] >= 0:
                pages[state["i"]].pack_forget()
            state["i"] = i
            pages[i].pack(fill="both", expand=True)
            for j, lb in enumerate(labels):
                lb.config(fg="#FFFFFF" if j == i else FG_DIM)

            tx, tw = cells[i].winfo_x(), cells[i].winfo_width()
            if animate and indicator.winfo_ismapped():
                sx, sw = indicator.winfo_x(), indicator.winfo_width() or tw
                self._tween("tab_ind", 0.0, 1.0, 200,
                            lambda t: place(sx + (tx - sx) * t,
                                            sw + (tw - sw) * t))
            else:
                place(tx, tw)

        for i, name in enumerate(names):
            cell = tk.Frame(bar, bg=BG)
            cell.pack(side="left", padx=(0, 2))
            lb = tk.Label(cell, text=name, bg=BG, fg=FG_DIM,
                          font=(UI_FONT, 12), padx=18, pady=10,
                          cursor=CURSOR_POINT)
            lb.pack()
            lb.bind("<Button-1>", lambda e, i=i: select(i))
            lb.bind("<Enter>", lambda e, lb=lb, i=i:
                    lb.config(fg="#FFFFFF") if state["i"] != i else None)
            lb.bind("<Leave>", lambda e, lb=lb, i=i:
                    lb.config(fg=FG_DIM) if state["i"] != i else None)
            labels.append(lb)
            cells.append(cell)

        self._pages = pages
        self._tab_select = select
        select(0, animate=False)

        def fixup():
            if cells and cells[0].winfo_width() > 1:
                place(cells[0].winfo_x(), cells[0].winfo_width())
            else:
                self.after(50, fixup)

        self.after(40, fixup)

    def _statusbar(self):
        # 状态栏：顶部一条 1px 分隔线，和内容区分开
        line = tk.Frame(self, bg=BORDER, height=1)
        line.pack(fill="x", side="bottom")

        bar = tk.Frame(self, bg=BG, height=34)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)

        self.status = tk.Label(bar, text="就绪", bg=BG, fg=FG_FAINT,
                               font=(UI_FONT, 10), anchor="w")
        self.status.pack(side="left", padx=20)

        # 右侧：进度条 + 计数，计数用强调色小胶囊
        self.prog = ttk.Progressbar(bar, mode="indeterminate", length=120)
        self.prog.pack(side="right", padx=(8, 20), pady=(34 - 3) // 2)

        self.count_pill = tk.Frame(bar, bg=BG3, padx=8, pady=2)
        self.count_lbl = tk.Label(self.count_pill, text="", bg=BG3,
                                  fg=ACCENT_HI, font=(UI_FONT, 10, "bold"))
        self.count_lbl.pack()

    def _bump_count(self):
        """计数胶囊轻微放大再回弹，给"又抓到一条"的即时反馈。"""
        try:
            cur = self.count_lbl.cget("font")
            big = (UI_FONT, 12, "bold")
            self.count_lbl.config(font=big, fg="#FFFFFF")
            self.after(120, lambda: self._safe_count_font(cur))
        except tk.TclError:
            pass

    def _safe_count_font(self, font):
        try:
            self.count_lbl.config(font=font, fg=ACCENT_HI)
        except tk.TclError:
            pass

    def _set_count(self, text):
        """右下角的计数胶囊。空文本时整个隐藏，不然会留个灰块。"""
        if text:
            self.count_lbl.config(text=text)
            if not self.count_pill.winfo_ismapped():
                self.count_pill.pack(side="right", pady=7)
        else:
            self.count_pill.pack_forget()

    # ---------- 组件 ----------
    def _field(self, parent, label, width=None, default=""):
        box = tk.Frame(parent, bg=parent.cget("bg"))
        tk.Label(box, text=label, bg=parent.cget("bg"), fg=FG_DIM,
                 font=(UI_FONT, 10), anchor="w").pack(fill="x",
                                                      pady=(0, 5))
        e = self._round_entry(box, width=width, height=36,
                              font_size=12)
        e.pack(fill="x" if not width else None)
        if default:
            e.insert(0, default)
        return box, e

    def _combo(self, parent, label, values, default=None, width=None):
        """圆角下拉框。

        ttk.Combobox 在 macOS 上用的是系统原生外观（带胶凳感），
        和自绘的圆角按钮放一起非常割裂。这里用「Canvas 圆角底 +
        无边框只读 Combobox 叠在上面」的做法统一观感。
        """
        box = tk.Frame(parent, bg=parent.cget("bg"))
        tk.Label(box, text=label, bg=parent.cget("bg"), fg=FG_DIM,
                 font=(UI_FONT, 10), anchor="w").pack(fill="x",
                                                      pady=(0, 5))

        H = 36
        wrap = tk.Frame(box, bg=parent.cget("bg"))
        wrap.pack(fill="x" if not width else None)

        cv = tk.Canvas(wrap, height=H, bg=parent.cget("bg"),
                       highlightthickness=0, bd=0)
        if width:
            px = tkfont.Font(font=(UI_FONT, 12)).measure("0") * width
            cv.config(width=max(80, px + 40))
            cv.pack()
        else:
            cv.pack(fill="x", expand=True)

        var = tk.StringVar()
        pick = default if default in values else (values[0] if values else "")
        var.set(pick)

        # ttk.Combobox 不接受 relief/bd，外观靠 ttk 样式控制
        cb = ttk.Combobox(cv, textvariable=var, values=values,
                          state="readonly", font=(UI_FONT, 12))
        state = {"over": False, "open": False}

        def redraw(_e=None):
            w = cv.winfo_width()
            if w < 10:
                self.after(30, redraw)
                return
            cv.delete("bg")
            edge = ACCENT if state["open"] else (
                BORDER_HI if state["over"] else BORDER)
            self._rr(cv, 1, 1, w - 1, H - 1, 7,
                     fill=BG3, outline=edge, width=1, tags="bg")
            cv.tag_lower("bg")
            # 右侧小三角
            ax, ay = w - 16, H / 2
            cv.create_polygon(ax - 4, ay - 2, ax + 4, ay - 2, ax, ay + 3,
                              fill=FG_DIM, outline="", tags="bg_arrow")
            cv.tag_raise("bg_arrow")

        def on_enter(_e):
            state["over"] = True
            redraw()

        def on_leave(_e):
            state["over"] = False
            state["open"] = False
            redraw()

        def on_open(_e):
            state["open"] = True
            redraw()

        cv.bind("<Configure>", redraw)
        cv.bind("<Enter>", on_enter)
        cv.bind("<Leave>", on_leave)
        cb.bind("<<ComboboxSelected>>", lambda e: (
            state.update(open=False), redraw()))
        cb.bind("<Button-1>", on_open)
        redraw()
        self.after(80, redraw)

        # 只读 Combobox 盖在 Canvas 上，去掉它自己的边框
        # 高度给足，字被压扁是因为 place 高度小于字体行高
        cb.place(x=10, y=(H - 30) // 2, relwidth=1.0, width=-34, height=30)
        try:
            cb.configure(background=BG3, foreground=FG,
                         selectbackground=BG3, selectforeground=FG)
        except tk.TclError:
            pass

        # 代理接口
        wrap.get = var.get
        wrap.set = var.set
        wrap.combobox = cb
        wrap.config = wrap.configure
        return box, wrap

    def _log_area(self, parent, height=6):
        # side="bottom" 很重要：先于表格 pack 到容器底部，
        # 这样表格 expand 时吃的是"剩余空间"，日志区不会被挤没。
        # 每行约 19px，加上内边距
        px = height * 19 + 26
        wrap = tk.Frame(parent, bg=BG, height=px)
        wrap.pack(fill="x", side="bottom", padx=18, pady=(6, 10))
        wrap.pack_propagate(False)
        txt = tk.Text(wrap, bg=BG2, fg=FG, relief="flat", wrap="word",
                      font=(MONO_FONT, 11), padx=12, pady=9,
                      insertbackground=FG, state="disabled", height=height)
        sb = tk.Scrollbar(wrap, command=txt.yview, bg=BG2, troughcolor=BG2,
                          borderwidth=0, width=10)
        txt.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        for tag, color in (("info", FG), ("ok", OK), ("warn", WARN),
                           ("err", ERR), ("dim", FG_DIM)):
            txt.tag_config(tag, foreground=color)
        return txt

    def _tree(self, parent, columns, height=9):
        # 高度固定，不 expand —— 之前 fill=both+expand 会把日志区挤成一条缝
        wrap = tk.Frame(parent, bg=BG)
        wrap.pack(fill="x", padx=18, pady=(10, 0))
        tv = ttk.Treeview(wrap, columns=[x[0] for x in columns],
                          show="headings", height=height)
        # 斑马纹：奇偶行不同底色，长表格更好扫读
        tv.tag_configure("odd", background=BG2)
        tv.tag_configure("even", background="#1F1F1F")
        tv.tag_configure("hover", background=BG4)

        def on_motion(e):
            row = tv.identify_row(e.y)
            for iid in tv.get_children():
                tags = [t for t in tv.item(iid, "tags") if t != "hover"]
                tv.item(iid, tags=tags)
            if row:
                tags = tv.item(row, "tags")
                tv.item(row, tags=list(tags) + ["hover"])

        def on_leave(_e):
            for iid in tv.get_children():
                tags = [t for t in tv.item(iid, "tags") if t != "hover"]
                tv.item(iid, tags=tags)

        tv.bind("<Motion>", on_motion)
        tv.bind("<Leave>", on_leave)

        for key, title, width, anchor in columns:
            tv.heading(key, text=title)
            tv.column(key, width=width, anchor=anchor,
                      stretch=(key in ("text", "desc")))
        sb = tk.Scrollbar(wrap, command=tv.yview, bg=BG2, troughcolor=BG2,
                          borderwidth=0, width=10)
        tv.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        # 日志区已经用 side="bottom" 占住了底部，这里 expand 吃剩余空间
        tv.pack(side="left", fill="both", expand=True)
        return tv

    def _write_log(self, text, level="info"):
        area = self.cur_log
        if area is None:
            return
        area.config(state="normal")
        area.insert("end", text + "\n", level)
        area.see("end")
        area.config(state="disabled")

    # ================= 标签页 1：关键词获客 =================
    def _tab_lead(self):
        f = tk.Frame(self, bg=BG)

        card, card_in = self._bordered(f)
        card.pack(fill="x", padx=18, pady=(16, 0))
        grid = tk.Frame(card_in, bg=BG2)
        grid.pack(fill="x", padx=18, pady=16)

        b, self.l_kw = self._field(
            grid, "① 搜索关键词 —— 想搜什么就填这里（多个用换行分隔）")
        b.pack(fill="x")

        r2 = tk.Frame(grid, bg=BG2)
        r2.pack(fill="x", pady=(10, 0))
        b, self.l_pages = self._field(r2, "每个词搜几页", width=10, default="3")
        b.pack(side="left", padx=(0, 12))
        b, self.l_count = self._field(r2, "每页作品数", width=10, default="20")
        b.pack(side="left", padx=(0, 12))
        b, self.l_sort = self._combo(r2, "排序", ["综合", "最新", "最多点赞"])
        b.pack(side="left")

        tk.Frame(grid, bg=BG3, height=1).pack(fill="x", pady=12)

        tk.Label(grid, text="筛选条件 —— 决定导出谁", bg=BG2, fg=ACCENT,
                 font=(UI_FONT, 12, "bold"), anchor="w").pack(fill="x")

        r3 = tk.Frame(grid, bg=BG2)
        r3.pack(fill="x", pady=(8, 0))
        b, self.l_ckw = self._field(
            r3, "② 评论关键词 —— 只保留评论里含这些词的（留空=全要）")
        b.pack(side="left", fill="x", expand=True, padx=(0, 12))
        b, self.l_ip = self._field(r3, "③ IP 属地（留空=不限）",
                                   width=14)
        b.pack(side="left")

        r4 = tk.Frame(grid, bg=BG2)
        r4.pack(fill="x", pady=(10, 0))
        b, self.l_max = self._field(r4, "命中多少条就停", width=12,
                                    default="50")
        b.pack(side="left", padx=(0, 12))
        b, self.l_minlike = self._field(r4, "评论最低点赞", width=12,
                                        default="0")
        b.pack(side="left", padx=(0, 12))
        self.l_only1 = tk.BooleanVar(value=True)
        tk.Checkbutton(r4, text="跳过作者本人的评论", variable=self.l_only1,
                       bg=BG2, fg=FG, selectcolor=BG3,
                       activebackground=BG2, activeforeground=FG,
                       font=(UI_FONT, 11)).pack(side="left")

        btns = tk.Frame(f, bg=BG)
        btns.pack(fill="x", padx=16, pady=(12, 0))
        self.l_btn = self._round_button(btns, text="开始获客", style="Go.TButton",
                                command=self._go_lead)
        self.l_btn.pack(side="left")
        self.l_stop = self._round_button(btns, text="停止", style="Stop.TButton",
                                 command=self._stop, state="disabled")
        self.l_stop.pack(side="left", padx=10)
        self._round_button(btns, text="导出 CSV",
                   command=self._export).pack(side="left", padx=10)
        tk.Label(btns, text="双击某行打开评论者主页", bg=BG, fg=FG_DIM,
                 font=(UI_FONT, 10)).pack(side="right")

        cols = [("nickname", "昵称", 130, "w"), ("ip", "IP", 70, "center"),
                ("digg", "赞", 55, "e"), ("text", "评论内容", 360, "w"),
                ("hit", "命中词", 90, "w"), ("time", "时间", 110, "center"),
                ("url", "主页", 160, "w")]
        # 日志先 pack 到页面底部，表格后建吃剩余空间。
        # 反过来会让表格把日志挤成 1px。
        self.log1 = self._log_area(f, height=4)
        self.tv1 = self._tree(f, cols, height=9)
        self.tv1.bind("<Double-1>", lambda e: self._open_row(self.tv1))
        return f

    def _go_lead(self):
        kws = [k.strip() for k in self.l_kw.get().splitlines() if k.strip()]
        if not kws:
            messagebox.showwarning("提示", "请输入搜索关键词")
            return
        ckws = [k.strip() for k in self.l_ckw.get().splitlines() if k.strip()]
        ips = [i.strip() for i in self.l_ip.get().splitlines() if i.strip()]
        try:
            pages = max(1, min(int(self.l_pages.get() or 3), 50))
            per = max(1, min(int(self.l_count.get() or 20), 20))
            limit = max(1, int(self.l_max.get() or 50))
            minlike = max(0, int(self.l_minlike.get() or 0))
        except ValueError:
            messagebox.showerror("提示", "页数/数量要填数字")
            return

        # 先给一个立刻可见的反馈 —— 之前点了什么都不变，让人以为坏了
        pass
        self._clear(self.tv1)
        self.results = []
        self.cur_log = self.log1
        self._write_log(f"开始：{len(kws)} 个关键词，最多 {limit} 条", "ok")
        self._show_banner(f"正在搜索「{kws[0]}」，请稍候…", "0 条")
        self._set_status("获客中…")
        self._set_count("0 条")
        self.l_btn.config(state="disabled", text="采集中…")
        self.l_stop.config(state="normal")
        self.prog.start(12)
        # 强制刷新一次，保证横幅和按钮文字立刻画出来
        self.update()

        cfg = {"kws": kws, "ckws": ckws, "ips": ips, "pages": pages,
               "per": per, "limit": limit, "minlike": minlike,
               "only1": self.l_only1.get(), "sort": self.l_sort.get()}
        if not self._start_worker(lambda w: self._run_lead(w, cfg), what="关键词获客"):
            return

    async def _run_lead(self, w, cfg):
        hits = 0
        seen = set()
        videos_scanned = 0
        comments_scanned = 0

        async with api.Client(COOKIE_PATH,
                                should_stop=lambda: self._stop_flag) as c:
            for kw in cfg["kws"]:
                if self._stop_flag or hits >= cfg["limit"]:
                    break
                w.msgq.put(("log", f"搜索「{kw}」…", "dim"))
                w.msgq.put(("banner", f"正在搜索「{kw}」的作品…", "准备中"))
                try:
                    videos, topics = await api.search_videos(c, kw, cfg["per"])
                except api.DouyinError as e:
                    w.msgq.put(("log", f"  搜索失败：{str(e)[:60]}", "err"))
                    continue

                if topics and cfg["pages"] > 1:
                    ch = topics[0]
                    w.msgq.put(("log", f"  深挖话题「{ch['name']}」",
                                "dim"))
                    try:
                        more = await api.topic_videos(
                            c, ch["ch_id"], pages=cfg["pages"],
                            per_page=cfg["per"], delay=1.0,
                            on_page=lambda n, g, new, t: w.msgq.put(
                                ("log", f"    第{n}页 +{new}（累计{t}）",
                                 "dim")))
                        have = {v["aweme_id"] for v in videos}
                        videos += [v for v in more
                                   if v["aweme_id"] not in have]
                    except api.DouyinError as e:
                        w.msgq.put(("log", f"    话题失败：{str(e)[:50]}",
                                    "warn"))

                w.msgq.put(("log", f"  {len(videos)} 条作品，开始扫评论",
                            "info"))
                w.msgq.put(("banner", f"扫评论中…（{kw}）", f"{hits} 条"))

                for v in videos:
                    if self._stop_flag or hits >= cfg["limit"]:
                        break
                    videos_scanned += 1
                    try:
                        rows, _ = await api.comments(c, v["aweme_id"],
                                                     limit=50, pages=2)
                    except api.DouyinError:
                        continue
                    comments_scanned += len(rows)

                    w.msgq.put(("log",
                                f"    {v['author'][:12]}：{len(rows)} 条评论",
                                "dim"))
                    for cm in rows:
                        if self._stop_flag or hits >= cfg["limit"]:
                            break
                        key = (cm.get("uid"), cm.get("text"))
                        if key in seen:
                            continue
                        seen.add(key)

                        if cfg["only1"] and cm.get("is_author"):
                            continue
                        if (cm.get("digg") or 0) < cfg["minlike"]:
                            continue

                        if cfg["ips"]:
                            ipl = cm.get("ip_label") or ""
                            if not any(ip in ipl for ip in cfg["ips"]):
                                continue

                        text = cm.get("text") or ""
                        hit = ""
                        if cfg["ckws"]:
                            matched = [x for x in cfg["ckws"] if x in text]
                            if not matched:
                                continue
                            hit = "、".join(matched)

                        hits += 1
                        w.msgq.put(("lead_row", {
                            "nickname": cm.get("nickname") or "",
                            "ip": cm.get("ip_label") or "",
                            "digg": cm.get("digg") or 0,
                            "text": text,
                            "hit": hit,
                            "time": cm.get("create") or "",
                            "url": cm.get("user_url") or "",
                            "uid": cm.get("uid") or "",
                            "video": v["url"],
                            "video_desc": v["desc"][:40],
                        }, None))

                    if hits >= cfg["limit"]:
                        w.msgq.put(("log",
                                    f"✓ 命中 {hits} 条，达上限停止", "ok"))
                        break
                    await asyncio.sleep(0.7)

        w.msgq.put(("log",
                    f"完成：扫 {videos_scanned} 条作品 / {comments_scanned} 条评论"
                    f"，筛出 {hits} 条", "ok"))



    # ================= 标签页 2：作品链接采集 =================
    def _tab_links(self):
        f = tk.Frame(self, bg=BG)
        card, card_in = self._bordered(f)
        card.pack(fill="x", padx=18, pady=(16, 0))
        inner = tk.Frame(card_in, bg=BG2)
        inner.pack(fill="x", padx=18, pady=16)

        # ---- 关键词批量下载 ----
        kwrow = tk.Frame(inner, bg=BG2)
        kwrow.pack(fill="x")
        b, self.k_kw = self._field(
            kwrow, "① 按关键词批量下载（填关键词，自动搜作品并下载）")
        b.pack(side="left", fill="x", expand=True, padx=(0, 12))

        kw2 = tk.Frame(inner, bg=BG2)
        kw2.pack(fill="x", pady=(10, 0))
        b, self.k_kw_count = self._field(kw2, "每个词搜多少条", width=12,
                                         default="20")
        b.pack(side="left", padx=(0, 12))
        b, self.k_kw_pages = self._field(kw2, "深挖话题页数", width=12,
                                         default="2")
        b.pack(side="left", padx=(0, 12))
        b, self.k_kw_dl = self._field(kw2, "下载前 N 个（0=全部）",
                                      width=16, default="10")
        b.pack(side="left", padx=(0, 12))
        self.k_kw_btn = self._round_button(kw2, text="搜索并下载",
                                   command=self._go_kw_download)
        self.k_kw_btn.pack(side="left")

        tk.Frame(inner, bg=BG3, height=1).pack(fill="x", pady=12)

        # ---- 或者贴链接 ----
        tk.Label(inner, text="② 或者贴作品链接（一行一个，视频和图文都支持）",
                 bg=BG2, fg=FG_DIM, font=(UI_FONT, 11),
                 anchor="w").pack(fill="x")
        self.k_links = tk.Text(inner, bg=BG3, fg=FG, relief="flat", height=5,
                               font=(MONO_FONT, 11), padx=10, pady=8,
                               insertbackground=FG)
        self.k_links.pack(fill="x", pady=(6, 10))

        opt = tk.Frame(inner, bg=BG2)
        opt.pack(fill="x")
        self.k_comment = tk.BooleanVar(value=True)
        self.k_download = tk.BooleanVar(value=False)
        for text, var in (("同时采评论", self.k_comment),
                          ("下载视频", self.k_download)):
            tk.Checkbutton(opt, text=text, variable=var, bg=BG2, fg=FG,
                           selectcolor=BG3, activebackground=BG2,
                           activeforeground=FG,
                           font=(UI_FONT, 11)).pack(side="left",
                                                          padx=(0, 20))
        b, self.k_dlmax = self._field(opt, "最多下载几个（0=全部）",
                                      width=16, default="0")
        b.pack(side="left")

        # 主页链接也能贴进来 —— 自动展开成前 N 页作品再下载
        sub = tk.Frame(inner, bg=BG2)
        sub.pack(fill="x", pady=(10, 0))
        self.k_expand = tk.BooleanVar(value=True)
        tk.Checkbutton(sub, text="链接里若有主页，自动展开成前",
                       variable=self.k_expand, bg=BG2, fg=FG,
                       selectcolor=BG3, activebackground=BG2,
                       activeforeground=FG,
                       font=(UI_FONT, 11)).pack(side="left")
        self.k_expand_pages = ttk.Entry(sub, width=5,
                                        font=(UI_FONT, 12))
        self.k_expand_pages.insert(0, "3")
        self.k_expand_pages.pack(side="left", padx=4)
        tk.Label(sub, text="页作品（每页约 18 条）", bg=BG2, fg=FG_DIM,
                 font=(UI_FONT, 11)).pack(side="left")

        btns = tk.Frame(f, bg=BG)
        btns.pack(fill="x", padx=16, pady=(12, 0))
        self.k_btn = self._round_button(btns, text="开始采集", style="Go.TButton",
                                command=self._go_links)
        self.k_btn.pack(side="left")
        self._round_button(btns, text="导出 CSV",
                   command=self._export).pack(side="left", padx=10)

        cols = [("digg", "点赞", 80, "e"), ("comment", "评论", 70, "e"),
                ("share", "转发", 70, "e"), ("collect", "收藏", 70, "e"),
                ("author", "作者", 120, "w"), ("desc", "文案", 380, "w"),
                ("time", "发布", 120, "center"), ("dur", "时长", 65, "center")]
        self.log2 = self._log_area(f, height=4)
        self.tv2 = self._tree(f, cols, height=9)
        self.tv2.bind("<Double-1>", lambda e: self._open_row(self.tv2))
        return f

    def _go_kw_download(self):
        """关键词 → 搜作品 → 批量下载。不采评论，纯粹为了拿视频文件。"""
        kws = [k.strip() for k in self.k_kw.get().splitlines() if k.strip()]
        if not kws:
            messagebox.showwarning("提示", "请输入关键词")
            return
        try:
            count = max(1, min(int(self.k_kw_count.get() or 20), 20))
            pages = max(1, min(int(self.k_kw_pages.get() or 2), 50))
            dlmax = max(0, int(self.k_kw_dl.get() or 0))
        except ValueError:
            messagebox.showerror("提示", "数量要填数字")
            return

        self._clear(self.tv2)
        self.results = []
        self.cur_log = self.log2
        self._set_status("搜索并下载…")
        # 停止标志由 _start_worker 统一清，这里不用管
        self.k_kw_btn.config(state="disabled", text="处理中…")
        self.k_btn.config(state="disabled")
        self.prog.start(12)
        self._show_banner(f"搜索「{kws[0]}」…", "准备中")
        self.update()

        cfg = {"kws": kws, "count": count, "pages": pages, "dlmax": dlmax,
               "comment": self.k_comment.get()}
        if not self._start_worker(lambda w: self._run_kw_download(w, cfg), what="关键词批量下载"):
            return

    async def _run_kw_download(self, w, cfg):
        found = {}
        async with api.Client(COOKIE_PATH,
                                should_stop=lambda: self._stop_flag) as c:
            for kw in cfg["kws"]:
                if self._stop_flag:
                    break
                w.msgq.put(("log", f"搜索「{kw}」…", "info"))
                w.msgq.put(("banner", f"搜索「{kw}」的作品…", "搜索中"))
                try:
                    videos, topics = await api.search_videos(c, kw,
                                                             cfg["count"])
                except api.DouyinError as e:
                    w.msgq.put(("log", f"  失败：{str(e)[:60]}", "err"))
                    continue

                for v in videos:
                    if v["aweme_id"] not in found:
                        found[v["aweme_id"]] = v

                # 深挖话题拿更多
                if topics and cfg["pages"] > 1:
                    for t in topics[:2]:
                        if self._stop_flag:
                            break
                        try:
                            w.msgq.put(("banner",
                                        f"深挖话题「{t['name']}」…", "搜索中"))
                            more = await api.topic_videos(
                                c, t["ch_id"], pages=cfg["pages"],
                                per_page=18, delay=0.9,
                                on_page=lambda n, g, new, tot: w.msgq.put(
                                    ("log", f"  第{n}页 +{new}（累计{tot}）",
                                     "dim")))
                            for v in more:
                                if v["aweme_id"] not in found:
                                    found[v["aweme_id"]] = v
                        except api.DouyinError:
                            continue

                w.msgq.put(("log",
                            f"  「{kw}」完成，累计 {len(found)} 条", "ok"))

        vids = sorted(found.values(), key=lambda x: x.get("digg", 0),
                      reverse=True)
        if not vids:
            w.msgq.put(("log", "没搜到任何作品", "warn"))
            return

        for v in vids:
            w.msgq.put(("row2", v, None))

        todo = vids if cfg["dlmax"] == 0 else vids[:cfg["dlmax"]]
        label = "+".join(cfg["kws"])[:20]
        sub = re.sub(r'[\\/:*?"<>|\s]+', "_", label)[:24]
        w.msgq.put(("log",
                    f"共搜到 {len(vids)} 条，开始下载 {len(todo)} 条", "info"))
        try:
            await self._download_batch(todo, label, w, subdir=sub)
        except Exception as e:  # noqa: BLE001
            w.msgq.put(("log", f"下载异常：{e}", "err"))

    def _go_links(self):
        raw = self.k_links.get("1.0", "end")
        ids, users, bad = [], [], []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            # 先试作品 ID。覆盖 /video/、/note/、modal_id=、纯数字、短链。
            # modal_id 优先于 /user/ —— 主页链接带 modal_id 时，
            # 用户看的是那条视频，不是要展开整个主页。
            aid, err = api.parse_aweme_id(line)
            if aid:
                ids.append(aid)
                continue

            m = re.search(r"/user/([A-Za-z0-9_\-]+)", line)
            if m and self.k_expand.get():
                users.append(m.group(1))
                continue
            if line.startswith("MS4wLjAB") and self.k_expand.get():
                users.append(line)
                continue

            bad.append(f"{line[:50]}（{err}）")

        if not ids and not users:
            detail = ""
            if bad:
                detail = "\n\n认不出这几行：\n" + "\n".join(bad[:3])
            messagebox.showwarning(
                "提示",
                "没找到作品链接或主页链接。\n\n"
                "支持：/video/、/note/、带 modal_id= 的页面链接、"
                "纯数字 ID、v.douyin.com 短链。" + detail)
            return
        try:
            dlmax = max(0, int(self.k_dlmax.get() or 0))
            expand_pages = max(1, min(int(self.k_expand_pages.get() or 3), 50))
        except ValueError:
            dlmax, expand_pages = 0, 3
        self._clear(self.tv2)
        self.results = []
        self.cur_log = self.log2
        self._set_status("采集中…")
        self.k_btn.config(state="disabled")
        self.prog.start(12)
        cfg = {"ids": ids, "users": users, "comment": self.k_comment.get(),
               "download": self.k_download.get(), "dlmax": dlmax,
               "expand_pages": expand_pages}
        if not self._start_worker(lambda w: self._run_links(w, cfg), what="链接采集"):
            return

    async def _run_links(self, w, cfg):
        ok = 0
        collected = []

        async with api.Client(COOKIE_PATH,
                                should_stop=lambda: self._stop_flag) as c:
            # 先把主页链接展开成作品
            for sec in cfg.get("users") or []:
                if self._stop_flag:
                    break
                w.msgq.put(("banner", "展开主页链接…", "准备中"))
                try:
                    prof = await api.user_profile(c, sec)
                    w.msgq.put(("log",
                                f"主页「{prof['nickname']}」展开 "
                                f"{cfg['expand_pages']} 页", "info"))
                    posts = await api.user_posts(
                        c, sec, pages=cfg["expand_pages"], per_page=18,
                        delay=0.9,
                        on_page=lambda n, g, new, t: w.msgq.put(
                            ("log", f"  第{n}页 +{new}（累计{t}）", "dim")))
                    for v in posts:
                        collected.append(v)
                        w.msgq.put(("row2", v, None))
                    w.msgq.put(("log",
                                f"  ✓ 从主页拿到 {len(posts)} 条", "ok"))
                except api.DouyinError as e:
                    w.msgq.put(("log", f"  主页失败：{str(e)[:60]}", "err"))

            # 再逐条处理作品链接
            for i, aid in enumerate(cfg["ids"], 1):
                if self._stop_flag:
                    break
                w.msgq.put(("log", f"[{i}/{len(cfg['ids'])}] {aid}", "dim"))
                try:
                    v = await api.video_detail(c, aid)
                except api.DouyinError as e:
                    w.msgq.put(("log", f"  失败：{str(e)[:50]}", "err"))
                    continue
                w.msgq.put(("row2", v, None))
                collected.append(v)
                ok += 1
                if cfg["comment"]:
                    try:
                        rows, _ = await api.comments(c, aid, limit=50, pages=1)
                        w.msgq.put(("log", f"  评论 {len(rows)} 条", "dim"))
                    except api.DouyinError:
                        pass
                await asyncio.sleep(0.7)

        w.msgq.put(("log",
                    f"完成：链接 {ok}/{len(cfg['ids'])} 条，"
                    f"共收集 {len(collected)} 条作品", "ok"))

        if cfg["download"] and collected:
            todo = collected if cfg["dlmax"] == 0 else collected[:cfg["dlmax"]]
            w.msgq.put(("log", f"  开始下载 {len(todo)} 个视频", "info"))
            # 下载可能很慢，单独 try 住，别让它把整个任务带崩
            try:
                res = await self._download_batch(todo, "链接作品", w)
                w.msgq.put(("log", f"  下载返回：{res}", "dim"))
            except Exception as e:  # noqa: BLE001
                import traceback
                w.msgq.put(("log", f"  下载异常：{e}", "err"))
                w.msgq.put(("log", traceback.format_exc()[-500:], "err"))

    async def _dl(self, v, w, subdir=""):
        """下载单个视频。返回 (状态, 字节数)，状态是 ok/skip/fail。"""
        import urllib.request

        out = os.path.join(OUT_DIR, "videos", subdir) if subdir else \
            os.path.join(OUT_DIR, "videos")
        os.makedirs(out, exist_ok=True)
        # 文件名带上文案前 20 字，方便事后翻看
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", (v.get("desc") or ""))[:20]
        name = f"{v['aweme_id']}{'_' + safe if safe else ''}.mp4"
        dest = os.path.join(out, name)

        if os.path.exists(dest) and os.path.getsize(dest) > 10240:
            return "skip", 0

        url = v.get("download_url")
        if not url:
            return "fail", 0

        # 先写 .part，成功才改名 —— 中断不会留下看起来完整的坏文件
        tmp = dest + ".part"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": api.UA,
                    "Referer": "https://www.douyin.com/",
                })
                with opener.open(req, timeout=180) as r, open(tmp, "wb") as fp:
                    total = 0
                    while True:
                        chunk = r.read(1 << 16)
                        if not chunk:
                            break
                        fp.write(chunk)
                        total += len(chunk)
                if total < 10240:
                    raise IOError(f"只有 {total} 字节，可能被限流")
                os.replace(tmp, dest)
                return "ok", total
            except Exception as e:  # noqa: BLE001
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                if attempt == 2:
                    w.msgq.put(("log",
                                f"    ✗ {v.get('desc', '')[:20]}：{str(e)[:50]}",
                                "err"))
                    return "fail", 0
                await asyncio.sleep(1.5 * (attempt + 1))
        return "fail", 0

    async def _download_batch(self, videos, label, w, subdir="", concurrency=3):
        """批量下载。用顺序下载 —— gather+Semaphore 在 asyncio.run 里会卡死。"""
        todo = [v for v in videos if v.get("download_url")]
        if not todo:
            w.msgq.put(("log", "  没有可下载的视频", "warn"))
            return {"ok": 0, "skip": 0, "fail": 0}

        total = len(todo)
        done = {"ok": 0, "skip": 0, "fail": 0}
        bytes_got = 0
        w.msgq.put(("log", f"  开始下载 {total} 个视频", "info"))

        for i, v in enumerate(todo, 1):
            if self._stop_flag:
                w.msgq.put(("log", "  已停止下载", "warn"))
                break
            try:
                st, n = await self._dl(v, w, subdir)
            except Exception as e:  # noqa: BLE001
                w.msgq.put(("log", f"    ✗ {str(e)[:60]}", "err"))
                st, n = "fail", 0
            done[st] += 1
            bytes_got += n
            mb = bytes_got / 1024 / 1024
            w.msgq.put(("banner",
                        f"下载中 {i}/{total}（成功 {done['ok']} · "
                        f"跳过 {done['skip']} · 失败 {done['fail']} · {mb:.0f} MB）",
                        f"{i}/{total}"))
            w.msgq.put(("log",
                        f"  [{i}/{total}] {v.get('desc', '')[:24] or v['aweme_id']}"
                        f" → {st}", "dim" if st == "skip" else "ok"))
            # 别打太密，给抖音留点余地
            await asyncio.sleep(0.4)

        w.msgq.put(("log",
                    f"  下载完成：成功 {done['ok']} / 跳过 {done['skip']}"
                    f" / 失败 {done['fail']}，共 {bytes_got / 1024 / 1024:.1f} MB",
                    "ok" if done["fail"] == 0 else "warn"))
        return done

    # ================= 标签页 3：主页作品 =================
    def _tab_user(self):
        f = tk.Frame(self, bg=BG)

        # ---- 输入区：紧凑单行 ----
        card, card_in = self._bordered(f)
        card.pack(fill="x", padx=18, pady=(16, 0))
        inner = tk.Frame(card_in, bg=BG2)
        inner.pack(fill="x", padx=18, pady=16)

        # 提示写具体。用户之前贴了 /user/self（自己的主页），
        # 那里面没有 sec_uid，接口会返回 UserId不合法。
        hint = tk.Frame(inner, bg=BG2)
        hint.pack(fill="x", pady=(0, 5))
        tk.Label(hint, text="对方的主页链接", bg=BG2, fg=FG_DIM,
                 font=(UI_FONT, 10), anchor="w").pack(side="left")
        tk.Label(hint,
                 text="  形如 douyin.com/user/MS4wLjAB…　"
                      "（自己的 /user/self 页不含 sec_uid，不能用）",
                 bg=BG2, fg="#5A6474",
                 font=(UI_FONT, 9), anchor="w").pack(side="left")

        row = tk.Frame(inner, bg=BG2)
        row.pack(fill="x")

        self.u_input = self._round_entry(row, height=36, font_size=12)
        self.u_input.pack(side="left", fill="x", expand=True, padx=(0, 12))

        self.u_pages = self._round_entry(row, width=4, height=36,
                                         font_size=12)
        self.u_pages.insert(0, "5")
        self.u_pages.pack(side="left", padx=(0, 8))
        tk.Label(row, text="页", bg=BG2, fg=FG_DIM,
                 font=(UI_FONT, 11)).pack(side="left", padx=(0, 14))

        self.u_download = tk.BooleanVar(value=False)
        tk.Checkbutton(row, text="同时下载视频", variable=self.u_download,
                       bg=BG2, fg=FG, selectcolor=BG3,
                       activebackground=BG2, activeforeground=FG,
                       font=(UI_FONT, 11)).pack(side="left", padx=(0, 10))

        self.u_dlmax = self._round_entry(row, width=4, height=36,
                                         font_size=12)
        self.u_dlmax.insert(0, "0")
        self.u_dlmax.pack(side="left")
        tk.Label(row, text="个", bg=BG2, fg=FG_DIM,
                 font=(UI_FONT, 11)).pack(side="left", padx=(4, 4))
        tk.Label(row, text="0=全部", bg=BG2, fg=FG_FAINT,
                 font=(UI_FONT, 9)).pack(side="left")

        # ---- 操作行 ----
        btns = tk.Frame(f, bg=BG)
        btns.pack(fill="x", padx=18, pady=(12, 0))
        self.u_btn = self._round_button(btns, text="开始采集",
                                        style="Go.TButton",
                                        command=self._go_user)
        self.u_btn.pack(side="left")
        self._round_button(btns, text="导出 CSV",
                           command=self._export).pack(side="left", padx=10)

        # 作者信息：放在按钮行右侧，不占垂直空间
        self.u_info = tk.Label(btns, text="", bg=BG, fg=FG_DIM, anchor="e",
                               font=(UI_FONT, 11))
        self.u_info.pack(side="right")

        # ---- 表格：固定 10 行高 ----
        cols = [("digg", "点赞", 80, "e"), ("comment", "评论", 70, "e"),
                ("share", "转发", 70, "e"), ("desc", "文案", 430, "w"),
                ("time", "发布", 120, "center"), ("dur", "时长", 65, "center")]
        # 日志先占底部，表格吃剩余空间
        self.log3 = self._log_area(f, height=4)
        self.tv3 = self._tree(f, cols, height=9)
        self.tv3.bind("<Double-1>", lambda e: self._open_row(self.tv3))
        return f

    def _go_user(self):
        target = self.u_input.get().strip()
        if not target:
            messagebox.showwarning("提示", "请输入主页链接")
            return
        try:
            pages = max(1, min(int(self.u_pages.get() or 5), 200))
            dlmax = max(0, int(self.u_dlmax.get() or 0))
        except ValueError:
            pages, dlmax = 5, 0
        self._clear(self.tv3)
        self.results = []
        self.cur_log = self.log3
        self.u_info.config(text="")
        self._set_status("采集中…")
        self.u_btn.config(state="disabled")
        self.prog.start(12)
        cfg = {"target": target, "pages": pages,
               "download": self.u_download.get(), "dlmax": dlmax}
        if not self._start_worker(lambda w: self._run_user(w, cfg), what="主页作品"):
            return

    async def _run_user(self, w, cfg):
        target, pages = cfg["target"], cfg["pages"]
        sec = None

        # 抖音自己的主页地址是 /user/self?from_tab_name=main，里面没有 sec_uid。
        # 之前会把 "self" 当 sec_uid 发给服务端，返回 status_code=2 UserId不合法。
        # 这种情况要明确告诉用户，而不是抛接口错误。
        if re.search(r"/user/self(\b|[/?#])", target) or target.strip() == "self":
            w.msgq.put(("log",
                        "这是你自己的主页地址（/user/self），里面没有 sec_uid。\n"
                        "请打开对方的个人主页，复制地址栏里 /user/MS4wLjAB... 那段。",
                        "err"))
            return

        m = re.search(r"/user/([A-Za-z0-9_\-]+)", target)
        if m:
            sec = m.group(1)
        elif target.startswith("MS4wLjAB"):
            sec = target

        # sec_uid 必须是 MS4wLjAB 开头，否则一定是解析错了
        if sec and not sec.startswith("MS4wLjAB"):
            w.msgq.put(("log",
                        f"「{sec}」不是有效的 sec_uid（应以 MS4wLjAB 开头）。\n"
                        "请复制对方主页地址里 /user/ 后面的完整一串。",
                        "err"))
            return

        async with api.Client(COOKIE_PATH,
                                should_stop=lambda: self._stop_flag) as c:
            if not sec:
                w.msgq.put(("log", f"搜索定位「{target}」…", "dim"))
                vids, _ = await api.search_videos(c, target, 20)
                from collections import Counter
                cands = Counter((v["author"], v["sec_uid"])
                                for v in vids if v["sec_uid"])
                if not cands:
                    w.msgq.put(("log", "没找到这个作者", "err"))
                    return
                (name, sec), _ = cands.most_common(1)[0]
                w.msgq.put(("log", f"定位到 {name}", "ok"))

            # 先拿作者资料。拿不到也不要直接失败 ——
            # 有些账号 profile 接口不认（私密、改过 sec_uid、风控），
            # 但作品列表还能取。降级继续。
            prof = None
            try:
                prof = await api.user_profile(c, sec)
                w.msgq.put(("uinfo",
                            f"{prof['nickname']}　粉丝 "
                            f"{api.human(prof['follower'])}"
                            f"　作品 {prof['aweme_count']}", None))
            except api.DouyinError as e:
                w.msgq.put(("log",
                            f"作者资料拿不到（{str(e)[:50]}），"
                            f"直接抓作品。用的 sec_uid：{sec}", "warn"))
            posts = await api.user_posts(
                c, sec, pages=pages, per_page=18, delay=1.0,
                on_page=lambda n, g, new, t: w.msgq.put(
                    ("log", f"  第{n}页 +{new}（累计{t}）", "dim")))
        posts.sort(key=lambda x: x["digg"], reverse=True)
        for v in posts:
            w.msgq.put(("row3", v, None))
        w.msgq.put(("log", f"✓ {len(posts)} 条作品", "ok"))

        if cfg["download"] and posts:
            todo = posts if cfg["dlmax"] == 0 else posts[:cfg["dlmax"]]
            # profile 可能为 None（上面降级过），用 sec_uid 前段当名字兜底
            who = (prof or {}).get("nickname") or sec[:16]
            w.msgq.put(("log",
                        f"  开始下载 {len(todo)} 个视频"
                        f"（共 {len(posts)} 条）", "info"))
            await self._download_batch(
                todo, who, w,
                subdir=re.sub(r'[\\/:*?"<>|\s]+', "_", who)[:24])

    # ================= 标签页 4：AI 热点分析 =================
    def _tab_ai(self):
        f = tk.Frame(self, bg=BG)

        card, card_in = self._bordered(f)
        card.pack(fill="x", padx=18, pady=(16, 0))
        inner = tk.Frame(card_in, bg=BG2)
        inner.pack(fill="x", padx=18, pady=16)

        r1 = tk.Frame(inner, bg=BG2)
        r1.pack(fill="x")
        b, self.ai_kw = self._field(
            r1, "赛道关键词 —— 填你要做的赛道，例如「露营」「租房」「考研」")
        b.pack(side="left", fill="x", expand=True, padx=(0, 12))

        r2 = tk.Frame(inner, bg=BG2)
        r2.pack(fill="x", pady=(10, 0))
        b, self.ai_videos = self._field(r2, "采多少条视频", width=10,
                                        default="20")
        b.pack(side="left", padx=(0, 12))
        b, self.ai_comments = self._field(r2, "每条视频采多少评论",
                                          width=14, default="10")
        b.pack(side="left", padx=(0, 12))
        b, self.ai_model = self._combo(
            r2, "分析模型", ["自动（用设置里的）", "deepseek-chat",
                             "deepseek-reasoner"], default="自动（用设置里的）")
        b.pack(side="left")

        btns = tk.Frame(f, bg=BG)
        btns.pack(fill="x", padx=16, pady=(12, 0))
        self.ai_btn = self._round_button(btns, text="拆解爆款", style="Go.TButton",
                                 command=self._go_ai)
        self.ai_btn.pack(side="left")
        self._round_button(btns, text="AI 设置",
                   command=self._open_ai_settings).pack(side="left", padx=10)
        self._round_button(btns, text="保存结果",
                   command=self._save_ai).pack(side="left")
        self.ai_cfg_lbl = tk.Label(btns, text="", bg=BG, fg=FG_DIM,
                                   font=(UI_FONT, 10))
        self.ai_cfg_lbl.pack(side="right")
        self._refresh_ai_label()

        wrap = tk.Frame(f, bg=BG)
        wrap.pack(fill="both", expand=True, padx=16, pady=(10, 12))
        self.ai_out = tk.Text(wrap, bg=BG2, fg=FG, relief="flat", wrap="word",
                              font=(UI_FONT, 12), padx=22, pady=18,
                              spacing1=0, spacing3=0, insertbackground=FG,
                              state="disabled", cursor="arrow",
                              selectbackground="#2f4f6f")
        sb = tk.Scrollbar(wrap, command=self.ai_out.yview, bg=BG2,
                          troughcolor=BG2, borderwidth=0, width=10)
        self.ai_out.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.ai_out.pack(side="left", fill="both", expand=True)
        # 排版层次：标题带左侧色条，正文留呼吸感，列表做悬挂缩进。
        # Tk Text 的 tag 支持 lmargin1/lmargin2（悬挂缩进）、spacing1（段前）、
        # spacing3（段后），够拼出接近 Markdown 阅读器的效果。
        for tag, cfg in (
            # 文档大标题
            ("doc", {"font": (UI_FONT, 20, "bold"), "foreground": "#ffffff",
                     "spacing1": 4, "spacing3": 14}),
            # 章节标题（#）
            ("h1", {"font": (UI_FONT, 16, "bold"), "foreground": "#ffffff",
                    "spacing1": 22, "spacing3": 14}),
            # 小节（##）
            ("h2", {"font": (UI_FONT, 13, "bold"), "foreground": ACCENT,
                    "spacing1": 14, "spacing3": 6}),
            ("h3", {"font": (UI_FONT, 13, "bold"), "foreground": "#dde5ee",
                    "spacing1": 12, "spacing3": 6}),
            # 正文
            ("body", {"font": (UI_FONT, 12), "foreground": FG,
                      "spacing1": 3, "spacing3": 7,
                      "lmargin1": 0, "lmargin2": 0}),
            # 列表：悬挂缩进，第二行对齐文字而不是符号
            ("li", {"font": (UI_FONT, 12), "foreground": FG,
                    "spacing1": 1, "spacing3": 5,
                    "lmargin1": 10, "lmargin2": 30}),
            ("li_num", {"font": (UI_FONT, 12), "foreground": FG,
                        "spacing1": 1, "spacing3": 5,
                        "lmargin1": 10, "lmargin2": 34}),
            # 强调
            ("bold", {"font": (UI_FONT, 12, "bold"), "foreground": "#ffffff"}),
            # 行内代码 / 文案原文
            # 行内代码/文案原文：只改字体和颜色，不加背景块 ——
            # 加了背景框在深色主题里像被选中的文本，容易被误读
            ("code", {"font": (MONO_FONT, 11), "foreground": "#E8C07D"}),
            # 分隔线：之前 #3a3f47 和背景太接近，几乎看不见
            ("hr", {"font": (UI_FONT, 7), "foreground": "#4a525e",
                    "spacing1": 14, "spacing3": 14}),
            # 引用块
            ("quote", {"font": (UI_FONT, 12), "foreground": "#a8b3c0",
                       "lmargin1": 16, "lmargin2": 16, "spacing1": 4,
                       "spacing3": 6}),
            # 数据行：赞/评/转/藏 这类指标，稍微上浮一点
            ("metrics", {"font": (UI_FONT, 11), "foreground": "#b8c4d0",
                         "spacing1": 2, "spacing3": 6,
                         "lmargin1": 0, "lmargin2": 0}),
            ("dim", {"foreground": FG_DIM, "font": (UI_FONT, 11)}),
            # 标题左侧的竖色条
            # 一级标题的竖条：亮蓝，粗
            ("bar1", {"foreground": "#4a9eff", "font": (UI_FONT, 16, "bold")}),
            # 二级标题的竖条：暗一点，避免和一级抢
            ("bar2", {"foreground": "#2f4a6b", "font": (UI_FONT, 13, "bold")}),
        ):
            self.ai_out.tag_config(tag, **cfg)
        return f

    def _refresh_ai_label(self):
        cfg = llm.resolve_config()
        ok = "✓" if cfg["api_key"] else "✗ 未配置 key"
        self.ai_cfg_lbl.config(
            text=f"{ok}　{cfg['model']} @ {cfg['base_url'].replace('https://', '')}")

    def _go_ai(self):
        kws = [k.strip() for k in self.ai_kw.get().splitlines() if k.strip()]
        if not kws:
            messagebox.showwarning("提示", "请输入关键词")
            return
        cfg = llm.resolve_config()
        if not cfg["api_key"]:
            if messagebox.askyesno("还没配置 AI",
                                   "没有检测到 API key。现在去设置？"):
                self._open_ai_settings()
            return
        try:
            nv = max(1, min(int(self.ai_videos.get() or 20), 50))
            nc = max(0, min(int(self.ai_comments.get() or 10), 50))
        except ValueError:
            messagebox.showerror("提示", "数量要填数字")
            return

        model = self.ai_model.get()
        model = None if model.startswith("自动") else model

        self.ai_out.config(state="normal")
        self.ai_out.delete("1.0", "end")
        self.ai_out.insert("end",
                           f"正在采集「{kws[0]}」的爆款视频与评论…\n", "dim")
        self.ai_out.config(state="disabled")

        self.ai_btn.config(state="disabled", text="拆解中…")
        self._show_banner(f"拆解「{kws[0]}」—— 正在采集爆款样本…", "")
        self._set_status("爆款拆解中…")
        self.prog.start(12)
        self.update()
        if not self._start_worker(lambda w: self._run_ai(w, kws, nv, nc, model), what="爆款拆解"):
            return

    async def _run_ai(self, w, kws, nv, nc, model):
        all_text = []
        for kw in kws:
            w.msgq.put(("log", f"【{kw}】开始采集", "ok"))
            w.msgq.put(("banner", f"第 1 步 / 3：采集「{kw}」赛道的视频", "采集中"))
            w.msgq.put(("btn", ("ai_btn", "① 采集视频…"), None))

            async with api.Client(COOKIE_PATH,
                                should_stop=lambda: self._stop_flag) as c:
                try:
                    videos, topics = await api.search_videos(c, kw, min(nv, 20))
                except api.DouyinError as e:
                    w.msgq.put(("log", f"  搜索失败：{str(e)[:60]}", "err"))
                    continue

                # 话题深挖：一个话题不够，挖前几个，样本才有代表性。
                # 拆解爆款最怕样本太窄 —— 只挖一个话题会把这个话题的打法
                # 当成整个赛道的打法。
                if topics:
                    for t in topics[:3]:
                        if len(videos) >= nv:
                            break
                        try:
                            more = await api.topic_videos(
                                c, t["ch_id"], pages=2, per_page=18,
                                delay=0.9)
                            have = {v["aweme_id"] for v in videos}
                            videos += [v for v in more
                                       if v["aweme_id"] not in have]
                            w.msgq.put(("log",
                                        f"  话题「{t['name']}」+{len(more)} 条",
                                        "dim"))
                        except api.DouyinError:
                            continue
                videos = sorted(videos, key=lambda v: v.get("digg", 0),
                                reverse=True)[:nv]
                w.msgq.put(("log", f"  拿到 {len(videos)} 条视频", "dim"))
                w.msgq.put(("banner", f"第 2 步 / 3：采集「{kw}」的评论", "采集中"))
                w.msgq.put(("btn", ("ai_btn", "② 采集评论…"), None))

                cmts = {}
                if nc > 0:
                    for i, v in enumerate(videos[:10], 1):
                        try:
                            rows, _ = await api.comments(
                                c, v["aweme_id"], limit=min(nc, 50), pages=1)
                            if rows:
                                cmts[v["aweme_id"]] = {
                                    "author": v["author"],
                                    "desc": v["desc"],
                                    "comments": rows,
                                }
                        except api.DouyinError:
                            pass
                        if i % 3 == 0:
                            w.msgq.put(("banner",
                                        f"第 2 步 / 3：评论采集中（已扫 {i} 条视频）",
                                        "采集中"))
                        await asyncio.sleep(0.5)

                hot = []
                try:
                    hot, _ = await api.hot_list(c, 15)
                except api.DouyinError:
                    pass

            w.msgq.put(("log", f"  评论样本 {len(cmts)} 组", "dim"))
            w.msgq.put(("banner",
                        f"第 3 步 / 3：拆解「{kw}」的爆款打法（约 30-60 秒）",
                        "分析中"))
            w.msgq.put(("btn", ("ai_btn", "③ AI 拆解中…"), None))

            try:
                text = llm.analyze_viral(kw, videos, cmts, hot, model=model)
            except llm.LLMError as e:
                w.msgq.put(("log", f"  模型调用失败：{str(e)[:120]}", "err"))
                all_text.append(f"# {kw}\n\n模型调用失败：{e}\n")
                continue

            all_text.append(f"# {kw}\n\n{text}\n")
            w.msgq.put(("log", f"  ✓ 拆解完成", "ok"))

        w.msgq.put(("ai_text", "\n\n---\n\n".join(all_text), None))
        w.msgq.put(("banner", "拆解完成 —— 可点「保存结果」导出", "完成"))

    def _insert_inline(self, text, base="body"):
        """处理行内的 **粗体** 和 `代码`，其余按 base 样式插入。"""
        import re as _re
        for part in _re.split(r"(\*\*.+?\*\*|`.+?`)", text):
            if not part:
                continue
            if part.startswith("**") and part.endswith("**") and len(part) > 4:
                self.ai_out.insert("end", part[2:-2], (base, "bold"))
            elif part.startswith("`") and part.endswith("`") and len(part) > 2:
                self.ai_out.insert("end", part[1:-1], (base, "code"))
            else:
                self.ai_out.insert("end", part, base)

    def _render_ai(self, text, animate=False):
        """把 Markdown 渲染成带层次的富文本。

        Tk 的 Text 不支持 HTML，只能靠 tag。这里手写一个小解析器，
        覆盖模型实际会输出的语法：标题、列表、粗体、行内代码、分隔线、引用。
        """
        import re as _re
        self._ai_md = text          # 原文留着，保存时用这个
        self.ai_out.config(state="normal")
        self.ai_out.delete("1.0", "end")

        lines = text.splitlines()
        first_heading_done = False
        # 用当前字体估一列多宽，算能放多少字符
        try:
            import tkinter.font as tkfont
            f = tkfont.Font(font=(UI_FONT, 12))
            col_w = max(1, f.measure("─"))
            w = self.ai_out.winfo_width()
            # 窗口还没完成布局时 winfo_width 是 1，这时用一个合理默认值
            avail_cols = max(30, (w - 56) // col_w) if w > 100 else 52
        except Exception:  # noqa: BLE001
            avail_cols = 52

        for raw in lines:
            line = raw.rstrip()
            stripped = line.lstrip()

            # 空行 -> 一个段落间距（不插入额外行，靠 tag 的 spacing 控制）
            if not stripped:
                continue

            # 分隔线：按控件实际宽度估算字符数，窗口宽窄都铺满
            if _re.fullmatch(r"-{3,}|_{3,}|\*{3,}", stripped):
                self.ai_out.insert("end", "─" * max(20, avail_cols) + "\n", "hr")
                continue

            # 标题
            m = _re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if m:
                level = len(m.group(1))
                title = m.group(2).strip()
                if level == 1 and not first_heading_done:
                    # 第一个一级标题当文档标题：大号，下面加一条线
                    first_heading_done = True
                    self._insert_inline(title, "doc")
                    self.ai_out.insert("end", "\n", "doc")
                    self.ai_out.insert("end", "─" * max(20, avail_cols) + "\n", "hr")
                elif level == 1:
                    # 一级标题：左侧亮色条 + 白字，条和字之间留 2 个空格
                    self.ai_out.insert("end", "▎  ", "bar1")
                    self._insert_inline(title, "h1")
                    self.ai_out.insert("end", "\n", "h1")
                elif level == 2:
                    self.ai_out.insert("end", "▎  ", "bar2")
                    self._insert_inline(title, "h2")
                    self.ai_out.insert("end", "\n", "h2")
                else:
                    self._insert_inline(title, "h3")
                    self.ai_out.insert("end", "\n", "h3")
                continue

            # 引用
            if stripped.startswith("> "):
                self.ai_out.insert("end", "│ ", "quote")
                self._insert_inline(stripped[2:], "quote")
                self.ai_out.insert("end", "\n", "quote")
                continue

            # 无序列表（支持 - * •）
            m = _re.match(r"^[-*•]\s+(.*)$", stripped)
            if m:
                self.ai_out.insert("end", "  •  ", "li")
                self._insert_inline(m.group(1), "li")
                self.ai_out.insert("end", "\n", "li")
                continue

            # 有序列表
            m = _re.match(r"^(\d+)[.)]\s+(.*)$", stripped)
            if m:
                self.ai_out.insert("end", f"  {m.group(1)}.  ", "li_num")
                self._insert_inline(m.group(2), "li_num")
                self.ai_out.insert("end", "\n", "li_num")
                continue

            # 数据行：含两个以上「赞/评/转/藏 + 数字」的，整体稍微提亮
            if len(_re.findall(r"[赞评转藏][\d.,]+[万亿]?", stripped)) >= 2:
                self.ai_out.insert("end", "  ", "body")
                self._insert_inline(stripped, "metrics")
                self.ai_out.insert("end", "\n", "metrics")
                continue

            # 普通段落
            self._insert_inline(stripped, "body")
            self.ai_out.insert("end", "\n", "body")

        self.ai_out.config(state="disabled")
        self.ai_out.see("1.0")

        if animate:
            self._replay_typing()

    def _replay_typing(self):
        """把刚渲染好的内容"重放"一遍：先清空，再按 tag 逐段插入。

        纯 tkinter 做不出真正的淡入，但 Text 的插入本身有先后，
        每 6ms 插一行，观感上就是文字在往下淌。
        """
        if getattr(self, "_typing", False):
            return
        self._typing = True

        # 收集每行的内容和主 tag
        lines = []
        total = int(self.ai_out.index("end-1c").split(".")[0])
        for i in range(1, total):
            content = self.ai_out.get(f"{i}.0", f"{i}.end")
            if not content:
                lines.append((None, ""))
                continue
            tags = self.ai_out.tag_names(f"{i}.0")
            main = next((t for t in tags if t in (
                "doc", "h1", "h2", "h3", "body", "li", "li_num",
                "hr", "quote", "metrics")), "body")
            lines.append((main, content))

        self.ai_out.config(state="normal")
        self.ai_out.delete("1.0", "end")
        self.ai_out.config(state="disabled")

        def push(i=0):
            if i >= len(lines):
                self._typing = False
                try:
                    self.ai_out.see("1.0")
                except tk.TclError:
                    pass
                return
            main, content = lines[i]
            if main is None:
                self.after(4, lambda: push(i + 1))
                return
            try:
                self.ai_out.config(state="normal")
                self.ai_out.insert("end", content + "\n", main)
                self.ai_out.config(state="disabled")
                self.ai_out.see("end")
            except tk.TclError:
                self._typing = False
                return
            self.after(6, lambda: push(i + 1))

        push()

    def _save_ai(self):
        # 存原始 Markdown。之前存的是渲染后的纯文本，标题的 # 全丢了。
        text = (getattr(self, "_ai_md", "") or "").strip()
        if not text:
            messagebox.showinfo("提示", "还没有分析结果")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".md", initialfile="viral_breakdown.md",
            filetypes=[("Markdown", "*.md"), ("文本", "*.txt")],
            title="保存拆解结果")
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        messagebox.showinfo("完成", f"已保存\n{path}")

    def _open_ai_settings(self):
        win = tk.Toplevel(self)
        win.title("AI 设置")
        win.geometry("640x420")
        win.configure(bg=BG)
        win.transient(self)

        cfg = llm.resolve_config()

        tk.Label(win, text="AI 接口设置", bg=BG, fg=FG,
                 font=(UI_FONT, 15, "bold")).pack(anchor="w", padx=24,
                                                        pady=(20, 4))
        tk.Label(win, text="默认 DeepSeek。换别的服务就改 base_url，"
                           "只要兼容 /chat/completions 都行。",
                 bg=BG, fg=FG_DIM, font=(UI_FONT, 11),
                 justify="left").pack(anchor="w", padx=24)

        form = tk.Frame(win, bg=BG)
        form.pack(fill="x", padx=24, pady=(14, 0))

        b, e_base = self._field(form, "接口地址 base_url")
        b.pack(fill="x", pady=(0, 10))
        e_base.delete(0, "end")
        e_base.insert(0, cfg["base_url"])

        b, e_model = self._field(form, "模型名 model")
        b.pack(fill="x", pady=(0, 10))
        e_model.delete(0, "end")
        e_model.insert(0, cfg["model"])

        b, e_key = self._field(form, "API Key（留空=保持原值）")
        b.pack(fill="x")
        e_key.config(show="•")

        msg = tk.Label(win, text="", bg=BG, fg=FG_DIM,
                       font=(UI_FONT, 11))
        msg.pack(anchor="w", padx=24, pady=(10, 0))

        def save():
            base = e_base.get().strip().rstrip("/")
            model = e_model.get().strip()
            key = e_key.get().strip()
            if not base or not model:
                msg.config(text="地址和模型名不能为空", fg=ERR)
                return
            lines = [f"DOUYIN_LLM_BASE_URL={base}",
                     f"DOUYIN_LLM_MODEL={model}"]
            if key:
                # 用户填的是新 key 就写进去；留空则沿用已有的
                lines.append(f"DEEPSEEK_API_KEY={key}")
            else:
                old = llm.resolve_config()["api_key"]
                if old:
                    lines.append(f"DEEPSEEK_API_KEY={old}")

            path = os.path.join(HOME, ".env")
            os.makedirs(HOME, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("# douyin-insight AI 配置\n")
                f.write("\n".join(lines) + "\n")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

            # 立刻生效
            for ln in lines:
                k, _, v = ln.partition("=")
                os.environ[k] = v
            self._refresh_ai_label()
            msg.config(text="✓ 已保存", fg=OK)
            win.after(700, win.destroy)

        def test():
            base = e_base.get().strip().rstrip("/")
            model = e_model.get().strip()
            key = e_key.get().strip() or llm.resolve_config()["api_key"]
            if not key:
                msg.config(text="没有 key，测不了", fg=ERR)
                return
            msg.config(text="测试中…", fg=WARN)
            win.update()

            def job():
                try:
                    r = llm.chat([{"role": "user", "content": "只回复两个字：可用"}],
                                 api_key=key, base_url=base, model=model,
                                 max_tokens=20, timeout=30)
                    win.after(0, lambda: msg.config(text=f"✓ 通了：{r[:20]}", fg=OK))
                except llm.LLMError as e:
                    win.after(0, lambda: msg.config(
                        text=f"✗ {str(e)[:100]}", fg=ERR))

            threading.Thread(target=job, daemon=True).start()

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=24, pady=(16, 20))
        self._round_button(btns, text="保存", style="Go.TButton",
                   command=save).pack(side="left")
        self._round_button(btns, text="测试连接", command=test).pack(side="left",
                                                            padx=10)
        self._round_button(btns, text="取消", command=win.destroy).pack(side="left")

    # ================= 标签页 5：链接转换 =================
    def _tab_convert(self):
        f = tk.Frame(self, bg=BG)
        card, card_in = self._bordered(f)
        card.pack(fill="x", padx=18, pady=(16, 0))
        inner = tk.Frame(card_in, bg=BG2)
        inner.pack(fill="x", padx=18, pady=16)

        b, self.v_in = self._field(inner,
                                   "粘贴主页链接 / 作品链接 / sec_uid / ID")
        b.pack(fill="x")
        self._round_button(inner, text="转换", style="Go.TButton",
                   command=self._go_convert).pack(anchor="w", pady=(10, 0))

        self.v_out = tk.Text(f, bg=BG2, fg=FG, relief="flat", height=12,
                             font=(MONO_FONT, 12), padx=14, pady=12,
                             insertbackground=FG, state="disabled")
        self.v_out.pack(fill="both", expand=True, padx=16, pady=14)
        return f

    def _go_convert(self):
        t = self.v_in.get().strip()
        out = []
        if not t:
            return
        m = re.search(r"/user/([A-Za-z0-9_\-]+)", t)
        if m:
            out = [("sec_uid", m.group(1)),
                   ("主页链接", f"https://www.douyin.com/user/{m.group(1)}")]
        else:
            # 作品 ID：/video/、/note/、modal_id=、纯数字、短链都能认
            aid, _err = api.parse_aweme_id(t)
            if aid:
                out = [("aweme_id", aid),
                       ("作品链接", f"https://www.douyin.com/video/{aid}")]
            elif t.startswith("MS4wLjAB"):
                out = [("sec_uid", t),
                       ("主页链接", f"https://www.douyin.com/user/{t}")]
        self.v_out.config(state="normal")
        self.v_out.delete("1.0", "end")
        if out:
            for k, v in out:
                self.v_out.insert("end", f"{k}:\n{v}\n\n")
            self._set_status("转换完成")
        else:
            self.v_out.insert("end", "认不出。请给主页链接、作品链接、sec_uid 或 ID。")
        self.v_out.config(state="disabled")

    # ================= 消息泵 =================
    def _pump(self):
        try:
            while True:
                kind, payload, level = self.msgq.get_nowait()
                if kind == "log":
                    self._write_log(payload, level or "info")
                elif kind == "lead_row":
                    self._add_lead(payload)
                elif kind == "row2":
                    self._add_video(self.tv2, payload)
                elif kind == "row3":
                    self._add_video(self.tv3, payload)
                elif kind == "banner":
                    self._show_banner(payload[0], payload[1])
                elif kind == "uinfo":
                    self.u_info.config(text=payload)
                elif kind == "btn":
                    name, label = payload
                    wdg = getattr(self, name, None)
                    if wdg:
                        wdg.config(text=label)
                elif kind == "ai_text":
                    if payload:
                        self._render_ai(payload, animate=True)
                elif kind == "done":
                    self._finish()
        except queue.Empty:
            pass
        self.after(80, self._pump)

    def _add_lead(self, r):
        idx = len(self.tv1.get_children())
        zebra = "even" if idx % 2 else "odd"
        self.tv1.insert("", "end", values=(
            r["nickname"], r["ip"], f"{r['digg']:,}", r["text"][:70],
            r["hit"], r["time"], r["url"]), tags=(r["url"], zebra))
        # 新行滚动到可见位置，配合"命中条数"的跳动，能看出来在长
        self.tv1.see(self.tv1.get_children()[-1])
        self._bump_count()
        self.results.append(r)
        n = len(self.results)
        self._set_count(f"命中 {n} 条")
        self._show_banner(f"采集中…已命中 {n} 条", f"{n} 条")

    def _add_video(self, tv, v):
        idx = len(tv.get_children())
        zebra = "even" if idx % 2 else "odd"
        tv.insert("", "end", values=(
            f"{v['digg']:,}", f"{v['comment']:,}", f"{v['share']:,}",
            f"{v['collect']:,}", v["author"], v["desc"][:60],
            v.get("create_time") or "",
            api.human_dur(v["duration_ms"])),
            tags=(v.get("url", ""), zebra))
        self.results.append(v)
        self._set_count(f"{len(self.results)} 条")

    def _reset_run_ui(self):
        """把「运行中」的界面状态复位。任务结束和启动被拒都要用。

        启动前会先把按钮置灰、进度条转起来；如果启动被拒又不复位，
        界面就永久卡在「采集中…」——用户会以为程序死了。
        """
        self.prog.stop()
        for name, label in (("l_btn", "开始获客"), ("k_btn", "开始采集"),
                            ("u_btn", "开始采集"), ("ai_btn", "拆解爆款"),
                            ("k_kw_btn", "搜索并下载")):
            w = getattr(self, name, None)
            if w:
                try:
                    w.config(state="normal", text=label)
                except tk.TclError:
                    pass
        try:
            self.l_stop.config(state="disabled")
        except tk.TclError:
            pass

    def _finish(self):
        # 工作线程发完 done 才算真正结束，这里才放开下一次启动
        self._busy = False
        self._reset_run_ui()
        n = len(self.results)
        if n:
            self._show_banner(f"完成 —— 命中 {n} 条，已保存到输出目录", f"{n} 条")
        else:
            self._show_banner("完成，但没有符合筛选条件的记录", "0 条")
        self._set_status("完成")
        self._auto_save()

    def _auto_save(self):
        if not self.results:
            return
        os.makedirs(OUT_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(OUT_DIR, f"result_{stamp}.csv")
        fields = list(self.results[0].keys())
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            wr = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            wr.writeheader()
            wr.writerows(self.results)
        self._write_log(f"已自动保存 {path}", "ok")

    def _clear(self, tv):
        for i in tv.get_children():
            tv.delete(i)

    def _open_row(self, tv):
        sel = tv.selection()
        if not sel:
            return
        tags = tv.item(sel[0], "tags")
        if tags and tags[0]:
            import webbrowser
            webbrowser.open(tags[0])

    def _export(self):
        if not self.results:
            messagebox.showinfo("提示", "还没有数据")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", initialfile="result.csv",
            filetypes=[("CSV", "*.csv")], title="导出 CSV")
        if not path:
            return
        fields = list(self.results[0].keys())
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            wr = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            wr.writeheader()
            wr.writerows(self.results)
        messagebox.showinfo("完成", f"已导出\n{path}")

    def _stop(self):
        self._stop_flag = True
        self._write_log("正在停止…", "warn")

    def _breathe_status(self):
        """状态文字亮度呼吸，提示"还在跑"。"""
        def up():
            self._safe_fg(self.status, FG)
            self.after(700, lambda: self._safe_fg(self.status, FG_FAINT))
        try:
            self.after(60, up)
        except tk.TclError:
            pass

    def _set_status(self, t):
        self.status.config(text=t)

    def _open_output(self):
        os.makedirs(OUT_DIR, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(OUT_DIR)          # noqa: S606
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", OUT_DIR])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", OUT_DIR])

    def _bg_task(self, work, on_error=None, poll_ms=80):
        """在后台线程跑 work()，结果回主线程。

        work 返回一个 callable，该 callable 在主线程执行。
        tkinter 不是线程安全的 —— 子线程里直接调 after / config
        会抛 "main thread is not in main loop"（实测踩过）。用队列过渡。

        work 抛异常时交给 on_error（也在主线程）。不传就打印到 stderr ——
        静默吞掉错误会让界面卡在「读取中…」，比报错更难查。
        """
        q = queue.Queue()

        def runner():
            try:
                q.put(("ok", work()))
            except Exception as e:  # noqa: BLE001
                q.put(("err", e))

        threading.Thread(target=runner, daemon=True).start()

        def poll():
            try:
                status, payload = q.get_nowait()
            except queue.Empty:
                self.after(poll_ms, poll)
                return
            if status == "ok":
                payload()
            elif on_error is not None:
                on_error(payload)
            else:
                import traceback
                traceback.print_exception(type(payload), payload,
                                          payload.__traceback__)

        self.after(poll_ms, poll)

    def _start_worker(self, coro_factory, *, what="任务"):
        """启动一个后台采集任务。已有任务在跑就拒绝，返回 False。

        之前 5 个入口都是直接 `self.worker = Worker(...)` ——
        self.worker 被覆盖，旧线程没人管，会一直跑下去。
        用户多点几次「开始采集」就有多个任务并发采同一批数据，
        都往一个消息队列里塞，看起来就是「一直在采集」停不下来。

        这里改成：上一个还活着就不让起新的，由「停止」或任务自然结束来收尾。
        """
        old = getattr(self, "worker", None)
        # is_alive() 在线程 start() 之后、真正进入 run() 之前可能还是 False，
        # 光靠它挡不住极快的连点。所以另外记一个「已启动」标志，
        # 由 done 事件清掉 —— 即工作线程发完 done 才算真的结束。
        if old is not None and (old.is_alive() or getattr(self, "_busy", False)):
            # 用状态栏和日志提示，不弹模态框。
            # 停止是在「上一个请求还在飞」的时候点的，用户这时常常已经把窗口
            # 切走或最小化；模态框在后台等着，整个界面看着就像卡死。
            self._set_status(f"{what}还在跑，先点「停止」或等它结束")
            self._write_log(
                f"没启动：{what}还在跑。等它结束，或者先点「停止」。"
                "同时跑两个任务会让数据混在一起。", "warn")
            self._show_banner(f"{what}还在跑", "未启动")
            self._reset_run_ui()   # 否则按钮停在「采集中…」再也点不动
            return False

        # 停止标志必须在这里统一清掉。
        # 之前放在各入口里，只有 3 个 tab 写了，关键词获客和爆款拆解漏了 ——
        # 点过「停止」之后那两页永远「开始」就立刻结束，什么都搜不到。
        self._stop_flag = False

        self.worker = Worker(self.msgq, coro_factory)
        self._busy = True
        self.worker.start()
        return True

    def _open_login(self):
        """登录窗口。上面一键从浏览器读，下面保留手动粘贴兜底。"""
        win = tk.Toplevel(self)
        win.title("设置登录")
        win.geometry("760x650")
        win.configure(bg=BG)
        win.transient(self)

        def state_of_browsers():
            """返回 (found_list, [每行的描述])。在后台线程里跑。"""
            import browser_cookie as bc
            found = bc.detect_browsers()
            parts = []
            for b in found:
                try:
                    n = len(bc._read_from(b, "douyin.com"))
                except Exception:  # noqa: BLE001
                    parts.append(f"{b['name']}（读取失败）")
                    continue
                if n == 0:
                    parts.append(f"{b['name']}（无抖音 cookie）")
                else:
                    parts.append(f"{b['name']} ✓ {n} 条")
            return found, parts

        # ---------- 一、自动获取 ----------
        tk.Label(win, text="一键获取登录态", bg=BG, fg=FG,
                 font=(UI_FONT, 14, "bold")).pack(anchor="w", padx=22,
                                                  pady=(20, 4))
        tk.Label(win, text=("直接读本机浏览器里已登录的抖音 cookie，"
                            "不用开调试端口，也不用按 F12。\n"
                            "macOS 首次会弹一次钥匙串授权框，点「允许」即可。"),
                 bg=BG, fg=FG_DIM, justify="left",
                 font=(UI_FONT, 10)).pack(anchor="w", padx=22)

        auto_row = tk.Frame(win, bg=BG)
        auto_row.pack(fill="x", padx=22, pady=(12, 2))

        detected = tk.Label(auto_row, text="检测中…", bg=BG, fg=FG_DIM,
                            font=(UI_FONT, 10), anchor="w", justify="left")
        detected.pack(side="left")

        auto_msg = tk.Label(win, text="", bg=BG, fg=FG_DIM, anchor="w",
                            justify="left", wraplength=690,
                            font=(UI_FONT, 10))
        auto_msg.pack(fill="x", padx=22, pady=(6, 0))

        # _round_button 返回 Canvas，没有 state 选项，用标志位挡重复点击
        busy = [False]

        def do_auto():
            if busy[0]:
                return
            busy[0] = True
            auto_msg.config(text="读取中…（钥匙串可能会弹授权框）", fg=WARN)

            def work():
                import browser_cookie as bc
                items, info = bc.read_cookies("douyin.com")
                import login as lm
                okk, text = lm.verify(items)
                if okk:
                    lm.save(items, COOKIE_PATH)
                return lambda: after_auto(okk, text, info["name"])

            def after_auto(okk, text, name):
                busy[0] = False
                if not okk:
                    auto_msg.config(text=f"✗ {text}", fg=ERR)
                    return
                auto_msg.config(text=f"✓ {name} · {text}", fg=OK)
                self._refresh_cookie()
                win.after(900, win.destroy)

            def failed(e):
                busy[0] = False
                auto_msg.config(text=f"✗ {e}", fg=ERR)

            self._bg_task(work, on_error=failed)

        auto_btn = self._round_button(auto_row, text="从浏览器自动获取",
                                      command=do_auto, style="Go.TButton")
        auto_btn.pack(side="right")

        def scan():
            def work():
                found, parts = state_of_browsers()
                return lambda: after_scan(found, parts)

            def after_scan(found, parts):
                if not found:
                    detected.config(text="没检测到支持的浏览器", fg=WARN)
                    return
                detected.config(text="  ·  ".join(parts), fg=FG)

            self._bg_task(work)

        scan()

        # ---------- 二、手动粘贴 ----------
        tk.Frame(win, bg=BORDER, height=1).pack(fill="x", padx=22, pady=(16, 0))

        tk.Label(win, text="手动粘贴", bg=BG, fg=FG,
                 font=(UI_FONT, 12, "bold")).pack(anchor="w", padx=22,
                                                  pady=(14, 2))
        tk.Label(win, text=("自动获取不行时用这个。浏览器打开 douyin.com 并登录 → "
                            "F12 → Network → 刷新 → 点第一个 www.douyin.com 请求 → "
                            "复制 Request Headers 里 Cookie 那一整行"),
                 bg=BG, fg=FG_DIM, justify="left", wraplength=700,
                 font=(UI_FONT, 10)).pack(anchor="w", padx=22)

        txt = tk.Text(win, bg=BG2, fg=FG, relief="flat", height=7,
                      font=(MONO_FONT, 10), padx=12, pady=10,
                      insertbackground=FG, highlightthickness=0)
        txt.pack(fill="both", expand=True, padx=22, pady=(8, 4))

        msg = tk.Label(win, text="", bg=BG, fg=FG_DIM,
                       font=(UI_FONT, 10), anchor="w")
        msg.pack(fill="x", padx=22)

        def do_save():
            raw = txt.get("1.0", "end").strip()
            if not raw:
                msg.config(text="粘点东西进来", fg=ERR)
                return
            import login as lm
            items = lm.parse_cookie_string(raw)
            if not items:
                msg.config(text="没解析出 cookie", fg=ERR)
                return
            msg.config(text=f"解析到 {len(items)} 个，验证中…", fg=WARN)

            def work():
                okk, text = lm.verify(items)
                if okk:
                    lm.save(items, COOKIE_PATH)
                return lambda: done(okk, text)

            def done(okk, text):
                if okk:
                    msg.config(text="✓ " + text, fg=OK)
                    self._refresh_cookie()
                    win.after(900, win.destroy)
                else:
                    msg.config(text="✗ " + text, fg=ERR)

            self._bg_task(work)

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=22, pady=(6, 16))
        self._round_button(btns, text="验证并保存",
                           command=do_save).pack(side="left")
        self._round_button(btns, text="取消",
                           command=win.destroy).pack(side="left", padx=10)


def main():
    # 打包自检：DOUYIN_SELFTEST=/path/out.json 时不做界面，
    # 只跑一次「从浏览器读 cookie」，把结果写成 JSON 后退出。
    # 用来确认 browser_cookie / _aes 在冻结环境里真的能 import 并工作。
    selftest = os.environ.get("DOUYIN_SELFTEST")
    if selftest:
        import json
        import traceback
        result = {"ok": False}
        try:
            import browser_cookie as bc
            result["frozen"] = bool(getattr(sys, "frozen", False))
            result["browsers"] = [
                {"key": b["key"], "name": b["name"]} for b in bc.detect_browsers()
            ]
            items, info = bc.read_cookies("douyin.com")
            result.update({
                "ok": True,
                "source": info["name"],
                "count": len(items),
                "has_login": bc.has_login(items),
            })
        except Exception as e:  # noqa: BLE001
            result["error"] = f"{type(e).__name__}: {e}"
            result["trace"] = traceback.format_exc()
        with open(selftest, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        return

    app = App()
    # 开发用：DOUYIN_PREVIEW=某个 .md 文件时，启动就渲染它，方便调排版
    _tab = os.environ.get("DOUYIN_TAB")
    if _tab and _tab.isdigit():
        app._tab_select(int(_tab))

    # 开发用：DOUYIN_OPEN_LOGIN=1 启动后直接弹出登录窗口。
    # 自绘按钮点不到，只能这样进，方便调界面和截图。
    if os.environ.get("DOUYIN_OPEN_LOGIN"):
        app.after(600, app._open_login)

    _pv = os.environ.get("DOUYIN_PREVIEW")
    if _pv and os.path.exists(_pv):
        try:
            with open(_pv, encoding="utf-8") as _f:
                app._tab_select(3)
                app._render_ai(_f.read())
        except OSError:
            pass
    # 双击启动时终端窗口会抢焦点，把界面提到最前
    app.lift()
    app.attributes("-topmost", True)
    app.after(800, lambda: app.attributes("-topmost", False))
    app.focus_force()
    app.mainloop()


if __name__ == "__main__":
    main()
