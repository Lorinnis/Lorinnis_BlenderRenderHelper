bl_info = {
    "name": "渲染助手 RenderHelper (渲染队列)",
    "author": "络琳尼丝_Lorinnis",
    "version": (1, 7, 7),
    "blender": (2, 93, 0),
    "location": "3D 视图 > 侧边栏(N) > 渲染助手",
    "description": "管理用户指定目录下的渲染队列；一键生成并执行批量渲染 BAT"
                   "（显示总进度与耗时预估，可选完成后关机、开始后退出 Blender）。",
    "category": "Render",
    "support": "COMMUNITY",
}

DEV_NAME = "络琳尼丝_Lorinnis"

import bpy
import os
import json
import time
import datetime

from bpy.props import (
    StringProperty,
    BoolProperty,
    PointerProperty,
)
from bpy.types import AddonPreferences, Operator, Panel, PropertyGroup


QUEUE_SUBDIR = "RenderQueue"
QUEUE_LIST_LIMIT = 20
BAT_NAME = "render_queue.bat"
BAT_EXT = ".bat"

# 渲染脚本用的「状态哨兵」：只有渲染真的跑完，Python 表达式才会写出这个文件。
# Blender 渲染失败时退出码仍然是 0（实测 3.6：报「图像过小」后 %errorlevel% = 0），
# 所以脚本层不能靠 errorlevel 判断成败，只能看这个文件有没有出现。
STATUS_FILENAME = "render_queue.status"
LOG_FILENAME = "render_queue.log"

# 逐工程耗时记录（脚本追加、插件读取）。有了它，下一次渲染在「开始之前」就能
# 报出总耗时预估；没有它，脚本只能等第一个工程跑完才有平均速度可用。
TIMES_FILENAME = "render_times.txt"
TIMES_HEADER = "#RenderHelper render times v1"
TIMES_CODECS = ("gbk", "utf-8")
TIMES_LIMIT = 2000

# 逐个工程渲染时用的表达式：先把哨兵删掉，渲染成功才写入 OK。
# 一旦 render() 抛异常（没相机、图像过小、显卡报错……），表达式在写文件前就中断，
# 哨兵文件不存在 —— 脚本据此判定该工程失败，而不是默默跳过。
RENDER_EXPR = ("import bpy,os;bpy.ops.render.render(animation=True);"
               "open(os.environ['RTA_STATUS'],'w').write('OK')")

# ---- 逐帧监视器 ----
#
# 为什么不让 cmd 去解析 Blender 打出来的逐帧耗时：Blender 的 Fra: 行是用 \r
# 原地刷新的，永远不会产生换行，cmd 的 for /f 只在换行处切行，读不到中间状态；
# 而且这些行和渲染输出混在同一个流里，想留下输出就必然连刷屏一起留下。
# 所以改由 Blender 自己在每帧结束（render_post 回调）时采样：本帧耗时、总帧数、
# 剩余时间都由它算，再用控制台 API 把一块固定的概况面板重绘一次，完整输出照旧
# 重定向进日志文件。
WATCH_FILENAME = "render_watch.py"
RAW_FILENAME = "render_blender.log"      # 简洁模式下 Blender 的完整输出（备查）
PROGRESS_FILENAME = "render_progress.txt"  # 每帧一行覆盖写（帧号|总帧|本帧|均值|剩余|总进度），供排错
RES_FILENAME = "render_res.txt"          # v1.7.2 的 GPU 采样器读数文件；v1.7.4 起不再产生，仅用于清理旧目录
STOP_FILENAME = "render_res.stop"        # v1.7.2 的采样器停止标志；v1.7.4 起不再产生，仅用于清理旧目录

# 关机倒计时脚本。v1.7.7 起，倒计时与「按任意键取消」不再由 BAT 里的 timeout 承担
# （原因见下面对 BAT 段落的大段注释与 SHUTDOWN_SCRIPT 头部），改由这个小脚本负责。
SHUTDOWN_FILENAME = "render_shutdown.ps1"

WATCH_SCRIPT = r'''# -*- coding: utf-8 -*-
#RenderHelper render watch v1
"""由 Lorinnis 渲染助手生成：命令行概况面板。请勿手改，下次开始渲染会重写。

render_post 在每帧渲染完成时回调，这里据此拿到「本帧真实耗时」，再按
「最近几帧的中位数 x 剩余帧数」推算剩余时间，比按工程平均估算准得多。

面板用 Win32 控制台 API 精确定位写屏：不清屏、不用 ANSI 转义、只重写内容
真正变了的那两行，刷新频率压到每 PANEL_INTERVAL 秒一次。满载渲染时写屏
同样要占字符合成与刷新的开销，所以这里刻意把刷新做得很省 —— 一帧 1 秒的
工程，整场渲染的写屏量不到 30 KB。

本脚本只统计帧号与时间，不采集 CPU / GPU 占用（v1.7.4 起移除）。
"""
import ctypes
import os
import sys
import time
import traceback
import unicodedata


# ---- 刷新节奏（与功耗直接相关）----
PANEL_INTERVAL = 1.0      # 面板整块重绘的最短间隔；末帧强制刷新，定格在 100%
SAVE_INTERVAL = 1.0       # 排错用进度文件的最短写入间隔
PANEL_MAX_ITEMS = 12      # 队列窗口最多显示项数，其余折叠成「上面/下面还有 N 个」


def _int(text, default=0):
    try:
        return int(str(text).strip())
    except Exception:
        return default


def _ints(text):
    """"|9|27" / "3 5" 这类串解析成整数列表（空项跳过，顺序不变）。"""
    out = []
    for piece in str(text or "").replace("|", " ").split():
        try:
            out.append(int(piece))
        except Exception:
            out.append(0)
    return out


def _names(text):
    return [p.strip() for p in str(text or "").split("|") if p.strip()]


def _dw(text):
    """显示宽度：中文字符算 2 格，控制台正是这么排的。"""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _clip(text, width):
    if width <= 0:
        return ""
    if _dw(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if used + step > width - 1:
            break
        out.append(ch)
        used += step
    return "".join(out) + "~"


def _pad(text, width):
    text = _clip(text, width)
    return text + " " * max(0, width - _dw(text))


def _fmt(seconds):
    """「1 小时 23 分」式的人类可读时长。"""
    try:
        seconds = int(round(float(seconds)))
    except Exception:
        return "?"
    if seconds <= 0:
        return "0秒"
    if seconds < 60:
        return "%d秒" % seconds
    hours, rest = divmod(seconds, 3600)
    minutes, sec = divmod(rest, 60)
    if hours:
        return "%d小时%d分" % (hours, minutes) if minutes else "%d小时" % hours
    return "%d分%d秒" % (minutes, sec) if sec else "%d分" % minutes


def _dur(seconds):
    if seconds < 10:
        return "%.2fs" % seconds
    if seconds < 100:
        return "%.1fs" % seconds
    return "%ds" % int(round(seconds))


def _clock(seconds):
    """HH:MM:SS；取不到可信时间时返回 --:--，不要编一个好看的数字。"""
    try:
        seconds = int(round(float(seconds)))
    except Exception:
        return "--:--"
    if seconds < 0 or seconds > 359999:
        return "--:--"
    return "%02d:%02d:%02d" % (seconds // 3600,
                               (seconds % 3600) // 60,
                               seconds % 60)


def _rule(width, char="-"):
    """通栏横线。整块面板只用一条（标题下方），所以只保留 ASCII 字符：
    制表符 ─ 属于「宽度不定」字符，中文字体里可能占两格，会把整行挤爆。"""
    return char * max(0, width)


class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _SMALL_RECT(ctypes.Structure):
    _fields_ = [("Left", ctypes.c_short), ("Top", ctypes.c_short),
                ("Right", ctypes.c_short), ("Bottom", ctypes.c_short)]


class _CSBI(ctypes.Structure):
    _fields_ = [("dwSize", _COORD), ("dwCursorPosition", _COORD),
                ("wAttributes", ctypes.c_ushort), ("srWindow", _SMALL_RECT),
                ("dwMaximumWindowSize", _COORD)]


class Screen(object):
    """固定面板：把整块文本写到屏幕缓冲区的指定行。

    为什么不用 ANSI 转义：cmd 的 VT 处理要额外打开，老系统或组策略禁用时
    会原样打印「[2K」之类的乱码；也不用 cls：整屏清空再重画会闪，宽屏上
    清屏本身的代价也更大。精确定位 + 只重写变化的行，既无闪烁也最省。
    """

    def __init__(self):
        self.ok = False
        self.handle = None
        self.k32 = None
        self.width = 76
        self.height = 25
        self.top = 0
        self.left = 0
        self.cache = {}
        self.used = 0
        self.first = True
        if os.name != "nt":
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateFileW.restype = ctypes.c_void_p
            k32.CreateFileW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_void_p]
            k32.SetConsoleCursorPosition.argtypes = [ctypes.c_void_p, _COORD]
            k32.FillConsoleOutputCharacterW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar, ctypes.c_ulong, _COORD,
                ctypes.POINTER(ctypes.c_ulong)]
            k32.WriteConsoleW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
            k32.GetConsoleScreenBufferInfo.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(_CSBI)]
            self.k32 = k32
            handle = k32.CreateFileW("CONOUT$",
                                     0x80000000 | 0x40000000, 3,
                                     None, 3, 0, None)
            if not handle or handle in (-1, 0xFFFFFFFFFFFFFFFF):
                return
            self.handle = handle
            self.ok = self.refresh()
        except Exception:
            self.ok = False

    def refresh(self):
        """读控制台尺寸与可见窗口位置；窗口被滚动/改动过就丢掉行缓存。"""
        if self.handle is None:
            return False
        info = _CSBI()
        try:
            if not self.k32.GetConsoleScreenBufferInfo(self.handle,
                                                       ctypes.byref(info)):
                return False
        except Exception:
            return False
        left = int(info.srWindow.Left)
        win_w = int(info.srWindow.Right) - left + 1
        width = min(win_w - 1, 78)
        height = int(info.srWindow.Bottom) - int(info.srWindow.Top) + 1
        top = int(info.srWindow.Top)
        # 太窄或太矮就交回单行模式：硬画只会把内容挤成一团
        if width < 40 or height < 14:
            return False
        if width != self.width or top != self.top or left != self.left:
            self.cache = {}
            self.used = 0
            self.first = True
        self.width = width
        self.height = height
        self.top = top
        self.left = left
        return True

    def paint(self, lines):
        """逐行比较，只重写变了的行；返回 False 表示这层已经不可用。"""
        if not self.ok or self.handle is None:
            return False
        if not self.refresh():
            self.ok = False
            return False
        try:
            bottom = self.top + self.height
            # 每个工程是独立的 Blender 进程，行缓存从空开始：先把自己面板下方
            # 整片区域擦干净，才不会留下上一个工程更高的面板尾巴。
            # 只在每次启动时做一次，代价是十几条清行调用，与逐帧刷新无关。
            if self.first:
                self.first = False
                for row in range(len(lines), self.height):
                    self._row(self.top + row, "")
            for row, text in enumerate(lines):
                y = self.top + row
                if y >= bottom:
                    break
                if self.cache.get(row) == text:
                    continue
                self.cache[row] = text
                self._row(y, text)
            # 面板变矮（例如失败提示消失）时把上次多出来的行擦干净
            for row in range(len(lines), self.used):
                y = self.top + row
                if y < bottom:
                    self._row(y, "")
            self.used = len(lines)
            self._cursor(min(self.top + len(lines), bottom - 1))
        except Exception:
            self.ok = False
            return False
        return True

    def _row(self, y, text):
        k32 = self.k32
        text = _clip(text, self.width)
        pad = self.width - _dw(text)
        buf = text + " " * (pad if pad > 0 else 0)
        count = ctypes.c_ulong(0)
        # 整行先涂空格：上一次更长的内容不会留残影
        k32.FillConsoleOutputCharacterW(self.handle, " ", self.width,
                                        _COORD(self.left, y),
                                        ctypes.byref(count))
        k32.SetConsoleCursorPosition(self.handle, _COORD(self.left, y))
        chars = len(buf.encode("utf-16-le")) // 2
        if chars > 0:
            k32.WriteConsoleW(self.handle, buf, chars,
                              ctypes.byref(count), None)

    def _cursor(self, y):
        try:
            self.k32.SetConsoleCursorPosition(self.handle,
                                              _COORD(self.left, y))
        except Exception:
            pass

    def close(self):
        if self.handle is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(self.handle)
            except Exception:
                pass
        self.handle = None
        self.ok = False


class Console(object):
    """单行兜底：拿不到控制台句柄时，退回「回车 + 补空格」的原地刷新。"""

    def __init__(self):
        self.fp = None
        self.width = 100
        try:
            cp = ctypes.windll.kernel32.GetConsoleOutputCP() or 936
        except Exception:
            cp = 936
        enc = "utf-8" if cp == 65001 else ("cp%d" % cp)
        try:
            self.fp = open("CONOUT$", "w", encoding=enc, errors="replace")
        except Exception:
            self.fp = sys.stderr if sys.stderr is not None else sys.stdout
        self.width = self._width()

    def _width(self):
        try:
            import msvcrt
            handle = msvcrt.get_osfhandle(self.fp.fileno())
            info = _CSBI()
            if ctypes.windll.kernel32.GetConsoleScreenBufferInfo(
                    handle, ctypes.byref(info)):
                # 用「窗口」宽度而不是「缓冲区」宽度：cmd 默认缓冲区 120 列、
                # 窗口只有 80 列，按 120 排版会在窗口边缘折行，反倒变成两行。
                w = int(info.srWindow.Right) - int(info.srWindow.Left) + 1
                if not (20 <= w <= 500):
                    w = int(info.dwSize.X)
                if 20 <= w <= 500:
                    return w
        except Exception:
            pass
        return 100

    def line(self, text):
        text = _clip(text, self.width - 1)
        pad = max(0, self.width - 1 - _dw(text))
        try:
            self.fp.write("\r" + text + " " * pad)
            self.fp.flush()
        except Exception:
            pass

    def newline(self):
        try:
            self.fp.write("\n")
            self.fp.flush()
        except Exception:
            pass


class Watch(object):

    def __init__(self):
        self.mode = (os.environ.get("RTA_MODE") or "detail").strip().lower()
        self.quiet = self.mode != "compact"
        self.status = os.environ.get("RTA_STATUS", "")
        self.progress = os.environ.get("RTA_PROGRESS", "")
        self.raw = os.environ.get("RTA_RAW", "")
        self.names = _names(os.environ.get("RTA_QUEUE", ""))
        self.est = _ints(os.environ.get("RTA_EST", ""))
        self.spents = _ints(os.environ.get("RTA_SPENTS", ""))
        self.failed = set(_ints(os.environ.get("RTA_FAILIDX", "")))
        self.failnote = (os.environ.get("RTA_FAILNOTE") or "").strip()
        self.name = os.environ.get("RTA_PROJ", "")
        self.total = max(1, _int(os.environ.get("RTA_TOTAL"), 1))
        self.done = max(0, _int(os.environ.get("RTA_DONE"), 0))
        self.fails = max(0, _int(os.environ.get("RTA_FAIL"), 0))
        self.tail = max(0, _int(os.environ.get("RTA_TAIL"), 0))
        self.elapsed0 = max(0, _int(os.environ.get("RTA_ELAPSED"), 0))
        self.clock_ok = (os.environ.get("RTA_CLOCK_OK") or "0").strip() == "1"
        index = _int(os.environ.get("RTA_INDEX"), 0)
        self.index = index if index > 0 else min(self.total, self.done + 1)
        self.screen = None if self.quiet else Screen()
        self.console = None
        self.t_start = time.time()
        self.t_last = self.t_start
        self.durs = []
        self.frames = 1
        self.step = 1
        self.t_paint = 0.0
        self.t_save = 0.0
        self.painted = False
        self.last_idx = 1
        self.broken = False

    # ---- 每帧 ----
    def arm(self, scene):
        try:
            self.step = max(1, int(getattr(scene.render, "frame_step", 1) or 1))
        except Exception:
            self.step = 1
        try:
            span = int(scene.frame_end) - int(scene.frame_start)
            self.frames = max(1, span // self.step + 1)
        except Exception:
            self.frames = 1
        self.t_start = time.time()
        self.t_last = self.t_start
        # 先把面板画出来：Blender 起渲染前有几秒空窗，不能一直白屏
        self.paint(1, 0.0, force=True)

    def average(self):
        seq = self.durs[1:] if len(self.durs) > 1 else []
        if not seq:
            return 0.0
        seq = sorted(seq[-5:])
        return seq[len(seq) // 2]

    def on_post(self, *args):
        # 2.8 之后 render_post 传的是 (scene, depsgraph)，老版本只有 (scene)，
        # 所以按可变参数收，别把版本差异写死在这。
        try:
            scene = args[0] if args else None
            if scene is None:
                import bpy
                scene = bpy.context.scene
            now = time.time()
            dur = now - self.t_last
            self.t_last = now
            self.durs.append(dur)
            start = int(scene.frame_start)
            idx = (int(scene.frame_current) - start) // max(1, self.step) + 1
            idx = max(1, min(self.frames, idx))
            self.paint(idx, dur)
        except Exception:
            pass

    def paint(self, idx, dur, force=False):
        self.last_idx = idx
        avg = self.average()
        left = self.frames - idx
        if left <= 0:
            remain = float(self.tail)
            known = True
        elif avg > 0:
            remain = avg * left + self.tail
            known = True
        else:
            remain = 0.0
            known = False
        done_frac = float(self.done) + float(idx) / float(max(1, self.frames))
        pct = int(round(100.0 * done_frac / float(self.total)))
        pct = max(0, min(100, pct))
        self.save(idx, dur, avg, remain if known else -1, pct)
        if self.quiet:
            return
        # 每帧重绘在空闲机器上约 0.3 ms，但渲染满载时实测 3.6 ms：按秒节流，
        # 末帧强制刷新一次，保证面板定格在 100%。
        now = time.time()
        finished = idx >= self.frames
        if not force and not finished and now - self.t_paint < PANEL_INTERVAL:
            return
        self.t_paint = now
        if self.screen is not None and self.screen.ok:
            if self.screen.paint(self._panel(idx, avg, remain, known, pct,
                                             finished)):
                self.painted = True
                return
            self.screen.close()
        self._fallback(idx, dur, remain, known, pct)
        self.painted = True

    def save(self, idx, dur, avg, remain, pct):
        # 这份文件只给排错看，运行中没有任何读取方，但「打开-截断-写-关闭」
        # 在本机每次要 4.6 ms，比渲染本身还贵。按 1 秒节流，末帧必写。
        if not self.progress:
            return
        now = time.time()
        if idx < self.frames and now - self.t_save < SAVE_INTERVAL:
            return
        self.t_save = now
        try:
            with open(self.progress, "w", encoding="ascii", errors="ignore") as fp:
                fp.write("%d|%d|%.3f|%.3f|%d|%d\n" % (
                    idx, self.frames, dur, avg, int(remain), pct))
        except Exception:
            pass

    # ---- 面板 ----
    def _panel(self, idx, avg, remain, known, pct, finished):
        scr = self.screen
        w = scr.width
        # 整块面板只画一条横线：标题下面那一道。早先是「居中标题条 + 统计线 +
        # 队列 + 底部」四条，11 行里 4 行是线，把内容切得支离破碎；现在靠
        # 统一缩进、定宽列和一处空行分组，层次反而更清楚。
        out = [" " + _clip("渲染助手 · 批量渲染队列", w - 1), _rule(w)]

        elapsed = self.elapsed0 + (time.time() - self.t_start)
        head = ["队列 %d 个" % self.total,
                "完成 %d" % max(0, self.done - self.fails)]
        if self.fails:
            head.append("失败 %d" % self.fails)
        head.append("已用 " + (_clock(elapsed) if self.clock_ok else "--:--"))
        total_est = sum(self.est)
        # 次要信息单独排队：宁可整项省掉，也不让这一行被裁成「目录 02_queue_AS~」
        # 这种半截字样（实测 78 列、目录名较长时就会发生）
        soft = []
        # 队列被截断时 est 也不全，此时不给「共约」这种会误导的总数
        if total_est > 0 and len(self.est) >= self.total:
            soft.append("共约 " + _fmt(total_est))
        folder = os.path.basename(os.path.dirname(self.raw)) if self.raw else ""
        if folder:
            soft.append("目录 " + folder)
        line = " " + " · ".join(head + soft)
        while soft and _dw(line) > w:
            soft.pop()
            line = " " + " · ".join(head + soft)
        # 极窄窗口（40 列）连核心统计都摆不下时，从后往前丢「已用」这类附加项；
        # 不丢的话 _clip 会把它切成「已用 00:1~」这种半截字样。
        while len(head) > 2 and _dw(line) > w:
            head.pop()
            line = " " + " · ".join(head + soft)
        out.append(line)

        # 队列窗口：固定高度，超出的折叠成「上面/下面还有 N 个」
        fixed = 7 + (1 if self.failnote else 0)
        # 给窗口留 3 行余量：面板正好铺满整屏时，收尾汇总一打印就会把标题顶出可视区
        # （20 行窗口 + 20 项队列实测如此）
        budget = max(3, min(PANEL_MAX_ITEMS, scr.height - fixed - 3))
        avail = budget
        if self.total > avail and budget > 4:
            avail = budget - 2
        total = self.total
        first, last = 1, total
        if total > avail:
            first = max(1, self.index - max(1, avail // 2) + 1)
            first = min(first, max(1, total - avail + 1))
            last = min(total, first + avail - 1)
        if first > 1:
            out.append("   … 上面还有 %d 个工程" % (first - 1))
        for i in range(first, last + 1):
            out.append(self._item(i, w, idx, finished))
        if last < total:
            out.append("   … 下面还有 %d 个工程" % (total - last))

        # 一条空行就够把「队列」和「进度」分成两块，比再画一道横线安静得多
        out.append("")
        bar_w = 20 if w >= 62 else 12
        filled = int(round(pct / 100.0 * bar_w))
        filled = max(0, min(bar_w, filled))
        if pct > 0 and filled < 1:
            filled = 1
        out.append(" 总进度 [%s] %3d%%   工程 %d/%d" % (
            "#" * filled + "-" * (bar_w - filled), pct,
            min(total, self.index), total))

        if known and remain > 0:
            tail = " 预计   剩余 %s" % _fmt(remain)
            if self.clock_ok:
                tail += " · 约 %s 完成" % time.strftime(
                    "%H:%M", time.localtime(time.time() + remain))
            out.append(tail)
        elif known:
            out.append(" 预计   即将完成")
        else:
            out.append(" 预计   剩余时间估算中（首帧完成后给出）")

        if self.broken:
            out.append(" 当前   帧 %d/%d · 渲染中断（原因见日志）" % (idx, self.frames))
        elif avg > 0:
            if finished:
                piece = "本工程完成"
            elif known:
                proj_left = remain - self.tail
                piece = ("本工程剩 %s" % _fmt(proj_left)) if proj_left > 1 else "即将完成"
            else:
                piece = "本工程计时中"
            head_cur = " 当前   帧 %d/%d · %s/帧" % (idx, self.frames, _dur(avg))
            cur = head_cur + " · " + piece
            # 40 列窗口塞不下「本工程剩 X」时整段省掉，别让 _clip 切成「本工程剩 4~」
            out.append(cur if _dw(cur) <= w else head_cur)
        else:
            out.append(" 当前   帧 %d/%d · 计时中" % (idx, self.frames))

        if self.failnote:
            note = " [!] %s 失败 · 原因见 %s" % (
                self.failnote,
                os.path.basename(self.raw) if self.raw else "日志")
            out.append(_clip(note, w))

        return out

    def _item(self, i, width, idx, finished):
        num_w = len(str(self.total))
        name = self.names[i - 1] if 0 < i <= len(self.names) else ""
        if not name:
            name = self.name if i == self.index else "…"
        name_w = max(12, min(34, width - num_w - 29))
        status_w = 6
        if i < self.index:
            if i in self.failed:
                status, info = "失败", "见日志"
            else:
                spent = self.spents[i - 1] if 0 < i <= len(self.spents) else 0
                status = "完成"
                info = _clock(spent)[3:] if spent > 0 else ""
        elif i == self.index:
            if self.broken:
                status, info = "失败", "中断"
            else:
                # 这一列给的是「本工程自己的完成度」。总进度下面已有独立进度条，
                # 若这里也写总数，就会出现「完成 33%」这种看着像本工程只做了
                # 三分之一的歧义（实测踩到）。
                spent = self.spents[i - 1] if 0 < i <= len(self.spents) else 0
                if finished and spent > 0:
                    # 有同源的真实用时就用它，跟上面几行保持同一种写法；
                    # 末个工程的用时脚本还没回填，这时才退化成 100%
                    status, info = "完成", _clock(spent)[3:]
                else:
                    own = int(round(100.0 * idx / float(max(1, self.frames))))
                    status = "完成" if finished else "渲染中"
                    info = "%d%%" % max(0, min(100, own))
        else:
            status = "等待"
            est = self.est[i - 1] if 0 < i <= len(self.est) else 0
            info = ("~" + _fmt(est)) if est > 0 else ""
        return "  [%s] %s  %s  %s" % (
            str(i).rjust(num_w), _pad(name, name_w),
            _pad(status, status_w), info)

    # ---- 兜底单行 ----
    def _fallback(self, idx, dur, remain, known, pct):
        if self.console is None:
            self.console = Console()
        avail = max(20, self.console.width - 1)
        bar_w = 10 if avail >= 52 else 6
        filled = max(0, min(bar_w, int(round(pct / 100.0 * bar_w))))
        if pct > 0 and filled < 1:
            filled = 1
        head = "[%d/%d] %3d%% [%s] " % (min(self.total, self.index), self.total,
                                        pct, "#" * filled + "-" * (bar_w - filled))
        # 窄窗口下不能再硬塞：按「帧号 → 本帧耗时 → 剩余」的优先级加字段，
        # 加不下就停，最后才把剩下的宽度给工程名（不足 8 格就整个省掉）。
        # 否则 40 列窗口会得到「[10/20] 47% [####] 镜头10_~ 帧 ~」这种半截字样。
        fields = ["帧 %d/%d" % (idx, self.frames)]
        rest = []
        if dur > 0:
            rest.append(_dur(dur) + "/帧")
        if known and remain > 0:
            rest.append("剩 " + _fmt(remain))
        elif not known:
            rest.append("剩待估算")
        used = _dw(head) + _dw(fields[0])
        for field in rest:
            need = _dw(field) + 3          # " · " 三个格子
            if avail - (used + need) < 9:  # 至少还给工程名留 8 格
                break
            fields.append(field)
            used += need
        room = avail - used - 1
        name_part = ""
        if room >= 8:
            name_part = _pad(_clip(self.name, room), room) + " "
        line = head + name_part + " · ".join(fields)
        self.console.line(line)

    def finish(self, ok):
        if self.quiet:
            return
        if self.screen is not None and self.screen.ok:
            # 面板模式下末帧已经强制定格，这里不再追加任何行（多写一行会把
            # 窗口顶下去）。渲染中途失败时补画一次，把当前项标成「失败」，
            # 免得面板一直停在「渲染中」骗人。
            if not ok:
                self.broken = True
                self.paint(self.last_idx, 0.0, force=True)
            return
        if self.console is None:
            return
        if self.painted:
            self.console.newline()
        spent = time.time() - self.t_start
        avg = self.average()
        bits = ["本工程 %s" % _fmt(spent), "%d 帧" % len(self.durs)]
        if avg > 0:
            bits.append("平均 %s/帧" % _dur(avg))
        if not ok:
            bits.append("渲染中断")
        self.console.line("  " + self.name + "  " + " · ".join(bits))
        self.console.newline()

    def close(self):
        if self.screen is not None:
            self.screen.close()


def main():
    import bpy
    watch = Watch()
    ok = False
    try:
        watch.arm(bpy.context.scene)
        bpy.app.handlers.render_post.append(watch.on_post)
        bpy.ops.render.render(animation=True)
        ok = True
    except Exception:
        traceback.print_exc()
    finally:
        try:
            bpy.app.handlers.render_post.remove(watch.on_post)
        except Exception:
            pass
        watch.finish(ok)
        watch.close()
    if ok and watch.status:
        try:
            with open(watch.status, "w") as fp:
                fp.write("OK")
        except Exception:
            traceback.print_exc()


if __name__ == "__main__":
    main()
'''

# 关机倒计时脚本（v1.7.7 新增）。
#
# 为什么单独拿一个 PowerShell 脚本负责倒计时和按键：
#   v1.7.6 及以前是 BAT 里逐秒 `timeout /t 1`，再用 `if errorlevel 1` 判断「用户按了
#   键」。实测（本机 Windows 11 22631）timeout 被按键打断后**仍然返回 0**，这个判断
#   永远不成立 —— 表现就是用户按了任意键，倒计时照旧往下走、最后照样关机，只有关掉
#   窗口（结束进程）才算取消。用户实机复现后报的正是这个现象。
#   这里改为直接读控制台输入记录：只认 KEY_EVENT 且 bKeyDown 的记录，鼠标点击、
#   窗口缩放不会误判；按下任何键都算数，不依赖任何退出码。
#
# 退出码（BAT 端按「完全相等」判断，凡是这四个以外的值一律当成「没跑起来」）：
#    0 = 数到 0，可以关机        10 = 用户按键取消
#   20 = 本窗口读不到键盘        30 = 检测异常
#   后三种一律**不关机**：用户取消不了的操作，宁可不做。
#   用 10/20/30 而不是 1/2/3，是为了让「脚本被组策略拦下」这类失败（PowerShell
#   自己就返回 1）不会被误判成「用户按了键」而打印一句「已取消关机」。
SHUTDOWN_SCRIPT = r'''# -*- coding: utf-8 -*-
#RenderHelper shutdown countdown v1
<#
 渲染助手 · 关机倒计时（由插件自动生成，请勿手改；下次开始渲染会重写）

 为什么不在 BAT 里用 timeout 数秒：
   timeout 被按键打断时返回的退出码不可靠（本机 Windows 11 22631 实测：打断后仍然
   返回 0），BAT 里 `if errorlevel 1` 永远等不到「用户按了键」，倒计时只能一路数到 0
   然后关机。这正是 v1.7.6 及以前「按任意键取消关机无效」的原因。

 这里直接读控制台输入记录：只认 KEY_EVENT 且 bKeyDown 的记录，鼠标点击、窗口缩放
 这类事件不会误判；按下任何键都算数，也不依赖任何退出码。

 退出码（BAT 端按「完全相等」判断；凡是这四个以外的值 —— 例如脚本被组策略拦住时
 PowerShell 自己返回的 1 —— 一律当成「根本没跑起来」，同样不关机）：
   0 = 数到 0，可以关机      10 = 按键取消
   20 = 读不到键盘，不关机   30 = 检测异常，不关机
#>
param(
    [int]$Seconds = 60
)

$ErrorActionPreference = 'Stop'

if ($Seconds -lt 1) { $Seconds = 1 }
if ($Seconds -gt 3600) { $Seconds = 3600 }

$Source = @'
using System;
using System.Runtime.InteropServices;

public static class RtaKeys
{
    private const int StdInput = -10;
    private const int RecordSize = 20;      // INPUT_RECORD 在 x86/x64 上都是 20 字节
    private const ushort KeyEvent = 1;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern IntPtr GetStdHandle(int handle);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetConsoleMode(IntPtr handle, out uint mode);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetNumberOfConsoleInputEvents(IntPtr handle, out uint count);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool ReadConsoleInputW(IntPtr handle, [Out] byte[] buffer,
                                                 uint length, out uint read);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool FlushConsoleInputBuffer(IntPtr handle);

    // stdin 是不是一块真控制台：拿不到控制台模式就说明输入被重定向了，
    // 这种情况下任何按键都到不了本进程，只能如实告诉调用方（返回 false）。
    public static bool IsConsole()
    {
        uint mode;
        return GetConsoleMode(GetStdHandle(StdInput), out mode);
    }

    public static void Flush()
    {
        FlushConsoleInputBuffer(GetStdHandle(StdInput));
    }

    public static bool AnyKeyDown()
    {
        IntPtr handle = GetStdHandle(StdInput);
        uint count;
        if (!GetNumberOfConsoleInputEvents(handle, out count) || count == 0) return false;
        if (count > 512) count = 512;
        byte[] buffer = new byte[count * RecordSize];
        uint read;
        if (!ReadConsoleInputW(handle, buffer, count, out read)) return false;
        for (int i = 0; i < read; i++)
        {
            int at = i * RecordSize;
            if (BitConverter.ToUInt16(buffer, at) != KeyEvent) continue;
            if (BitConverter.ToInt32(buffer, at + 4) == 0) continue;   // 0 = 抬起
            FlushConsoleInputBuffer(handle);
            return true;
        }
        return false;
    }
}
'@

$mode = 'none'

try {
    Add-Type -TypeDefinition $Source -ErrorAction Stop
    if ([RtaKeys]::IsConsole()) { $mode = 'native' }
} catch {
    $mode = 'none'
}

if ($mode -ne 'native') {
    # 这里刻意不再退回 [Console]::KeyAvailable：实测它统计的是「控制台输入缓冲区里
    # 有没有任何记录」，窗口焦点/尺寸变化也会让它一直为真，接上去等于「一进倒计时
    # 就取消」。与其给一个假的取消按钮，不如如实说明并**不关机**。
    Write-Host "  [!] 本窗口读不到键盘输入（不是可交互的命令行，或 PowerShell 无法编译检测代码）。"
    Write-Host "      无法提供「按任意键取消」，已跳过自动关机，请确认渲染结果后手动关机。"
    exit 20
}

# 渲染过程中可能在窗口里留下的按键（窗口有焦点时 cmd 不读取，会一直排队）
# 必须在这里清掉：否则倒计时一开始就被当成「用户按了键」直接取消。
[RtaKeys]::Flush()

# 「按任意键取消」的说明放在这里、而不是 BAT 里：Add-Type 要调一次 csc
# （本机冷启动实测 0.6~7 秒），在它跑完之前按键是收不到的。说明文字与检测
# 就绪必须是同一时刻，用户看到的每一句「按任意键取消」才都作数。
Write-Host "    现在按任意键 = 取消关机（取消后本窗口保持打开）"
Write-Host "    直接关闭本窗口 = 同样取消关机"
Write-Host ("    关机倒计时 {0} 秒 ... 按任意键取消" -f $Seconds)

# 用单调计时器而不是系统时钟：渲染跑几个小时之后，系统时间可能被 NTP 校正跳一下
$watch = [Diagnostics.Stopwatch]::StartNew()
$shown = $Seconds

while ($true) {
    $left = $Seconds - [int][Math]::Floor($watch.Elapsed.TotalSeconds)
    if ($left -le 0) { break }
    $pressed = $false
    try {
        $pressed = [RtaKeys]::AnyKeyDown()
    } catch {
        Write-Host "  [!] 按键检测失效，已跳过自动关机，请手动关机。"
        exit 30
    }
    if ($pressed) { exit 10 }
    if ($left -ne $shown) {
        $shown = $left
        if ($left -le 10 -or ($left % 5) -eq 0) {
            Write-Host ("    关机倒计时 {0} 秒 ... 按任意键取消" -f $left)
        }
    }
    Start-Sleep -Milliseconds 120
}

exit 0
'''

BAT_MARKER = "RenderHelper queue script"
# 切代码页后用来「重启一次解析」的环境变量标记，名字取生僻些避免撞车
BAT_CP_GUARD = "RTA_BAT_CODEPAGE_READY"

ORDER_FILENAME = "queue_order.json"

# 「本插件确实把哪些工程加进过队列」的登记表。重置 / 删除其它工程只删登记过的，
# 避免把用户自己放在该目录里的原工程一并删掉（实机复现过数据丢失）。
MANAGED_FILENAME = "render_queue_managed.txt"

CONFIG_FILENAME = "Lorinnis_RenderHelper_config.json"
CONFIG_VERSION = 3
CONFIG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# 进度条格数；每一个工程的进度是生成脚本时就能算好的常数，因此进度条不必在
# cmd 里循环拼字符串（一旦用 EnableDelayedExpansion，文件名里的 ! 就会被吃掉）。
BAR_WIDTH = 20

# 概况面板：整条队列一次写进环境变量传给监视器，避免渲染中反复读磁盘。
# cmd 单个环境变量上限 32767 字符，队列特别长时截断（面板用「…」占位），
# 只是显示不全，不影响渲染本身。
PANEL_ENV_LIMIT = 300

# 关机前的反悔时间（秒）。由 render_shutdown.ps1 逐秒报数，任意键取消。
SHUTDOWN_SECONDS = 60

# 「开始渲染后退出 Blender」的延迟：等命令行窗口真的弹出来、脚本开始读盘之后再退，
# 免得用户看到的是「窗口没起来、Blender 也没了」。
QUIT_DELAY = 1.2


_ADDON_ID = "" if __name__ == "__main__" else __name__


def human_size(size):
    try:
        size = float(size)
    except Exception:
        return "?"
    if size >= 1024 * 1024:
        return "%.1f MB" % (size / 1048576.0)
    if size >= 1024:
        return "%.1f KB" % (size / 1024.0)
    return "%d B" % int(size)


def shorten_path(path, limit=46):
    path = path or ""
    if len(path) <= limit:
        return path
    return "…" + path[-(limit - 1):]


def format_seconds(seconds):
    """把秒数写成「1 小时 23 分 / 6 分 50 秒」。"""
    try:
        seconds = int(round(float(seconds)))
    except Exception:
        return "未知"
    if seconds <= 0:
        return "未知"
    if seconds < 60:
        return "%d 秒" % seconds
    hours, rest = divmod(seconds, 3600)
    minutes, sec = divmod(rest, 60)
    if hours:
        return ("%d 小时 %d 分" % (hours, minutes)) if minutes else ("%d 小时" % hours)
    return ("%d 分 %d 秒" % (minutes, sec)) if sec else ("%d 分" % minutes)


def progress_bar(done, total, width=BAR_WIDTH):
    """已完成 done / 共 total 的进度条。除以 0 与负数都做了保护。"""
    if total <= 0:
        return "-" * width
    ratio = float(done) / float(total)
    ratio = max(0.0, min(1.0, ratio))
    filled = int(round(ratio * width))
    if done > 0 and filled < 1:
        filled = 1
    return "#" * filled + "-" * (width - filled)


def get_prefs():
    if not _ADDON_ID:
        return None
    try:
        addon = bpy.context.preferences.addons.get(_ADDON_ID)
    except Exception:
        return None
    if addon is None:
        return None
    return getattr(addon, "preferences", None)


_config_state = {
    "saved": "",
    "path": "",
    "error": "",
    "last": None,
    "busy": False,
    "warned": False,
    "updated": "",
    "has_file": False,
}


def _addon_dir():
    if not _ADDON_ID:
        return ""
    try:
        path = os.path.abspath(__file__)
    except Exception:
        return ""
    folder = os.path.dirname(path)
    if not folder or not os.path.isdir(folder):
        return ""
    return folder


def _config_paths():
    """配置文件固定放在插件所在目录（与本 .py 同级），不写进渲染队列目录。"""
    if not _ADDON_ID:
        return []
    folder = _addon_dir()
    if not folder:
        return []
    return [os.path.join(folder, CONFIG_FILENAME)]


def _parse_stamp(text):
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        return datetime.datetime.strptime(text.strip(), CONFIG_TIME_FORMAT)
    except Exception:
        return None


def _load_config_file(path):
    """读取单个配置文件，返回 (队列目录, 时间戳, 是否显式记录时间, 错误说明)。"""
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception as exc:
        return "", None, False, "%s（%s）" % (os.path.basename(path), exc)
    if not isinstance(data, dict):
        return "", None, False, "%s（内容不是 JSON 对象）" % os.path.basename(path)
    raw = data.get("queue_dir")
    if not isinstance(raw, str):
        return "", None, False, "%s（缺少 queue_dir 字段）" % os.path.basename(path)
    stamp = _parse_stamp(data.get("updated"))
    if stamp is not None:
        return raw.strip(), stamp, True, ""
    # 兼容旧版本配置（没有 updated 字段）：退回用文件修改时间比较新旧
    try:
        stamp = datetime.datetime.fromtimestamp(os.path.getmtime(path))
    except Exception:
        stamp = datetime.datetime.min
    return raw.strip(), stamp, False, ""


def _read_config():
    """读取全部候选配置，取「最后写入」的那一份。

    旧实现按固定顺序取第一个能解析的文件，只要插件目录里留着一份旧配置，
    新写入的值就会在下次启动时被旧值顶掉——这正是「路径一直回到第一次设置」的根源。
    这里改为按写入时间取最新，且显式记录的 updated 优先于文件修改时间。
    """
    problems = []
    best_value = ""
    best_path = ""
    best_score = None
    best_stamp = None
    found = False
    for path in _config_paths():
        if not os.path.isfile(path):
            continue
        value, stamp, explicit, err = _load_config_file(path)
        if err:
            problems.append(err)
            continue
        found = True
        if not value:
            continue
        score = (1 if explicit else 0, stamp)
        if best_score is None or score > best_score:
            best_value, best_path, best_score, best_stamp = value, path, score, stamp
    _config_state["has_file"] = found
    if best_path:
        try:
            _config_state["updated"] = best_stamp.strftime(CONFIG_TIME_FORMAT)
        except Exception:
            pass
        return normalize_dir(best_value), best_path, ""
    return "", "", "；".join(problems)


def now_stamp():
    try:
        return datetime.datetime.now().strftime(CONFIG_TIME_FORMAT)
    except Exception:
        return ""


def _atomic_write_json(path, payload):
    """原子写入：临时文件 + fsync + 替换，避免写一半或被杀进程时留下坏 JSON。"""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=1)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


def normalize_dir(value):
    """统一路径写法：展开 // 相对路径、合并重复分隔符、去掉结尾分隔符。

    这样同一个目录只会得到同一种字符串，面板显示干净，也不会因为多写一个
    反斜杠就被当成"改过目录"。
    """
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        try:
            value = bpy.path.abspath(value)
        except Exception:
            pass
    try:
        value = os.path.normpath(value)
    except Exception:
        pass
    return value


def _write_config(value):
    """写入配置文件，然后回读校验，写入即验证。"""
    updated = now_stamp()
    payload = {"version": CONFIG_VERSION, "queue_dir": value, "updated": updated}
    paths = _config_paths()
    if not paths:
        return False, "", "插件不是以插件方式加载，无法定位配置文件"
    problems = []
    written = []
    for path in paths:
        try:
            _atomic_write_json(path, payload)
            written.append(path)
        except Exception as exc:
            problems.append("%s（%s）" % (path, exc))
    if not written:
        return False, "", "；".join(problems)
    value_now, path_now, _err = _read_config()
    if value_now != value:
        return False, written[0], "写入后回读不一致（当前读到：%s）%s" % (
            value_now or "空",
            "；" + "；".join(problems) if problems else "")
    _config_state["updated"] = updated
    return True, path_now or written[0], ""


def persist_queue_dir(value, force=False):
    if not _ADDON_ID:
        return ""
    value = normalize_dir(value)
    if _config_state["busy"]:
        return ""
    # 上一次写失败时不再短路，允许重试修复
    if not force and _config_state["last"] == value and not _config_state["error"]:
        return ""
    _config_state["busy"] = True
    try:
        ok, path, err = _write_config(value)
    finally:
        _config_state["busy"] = False
    if not ok:
        _config_state["error"] = err
        if not _config_state["warned"]:
            _config_state["warned"] = True
            print("[渲染助手] 队列目录写入配置文件失败：%s" % err)
        return err or "写入配置文件失败"
    _config_state["saved"] = value
    _config_state["path"] = path
    _config_state["error"] = ""
    _config_state["last"] = value
    _config_state["warned"] = False
    return ""


_config_state["saved"], _config_state["path"], _config_state["error"] = _read_config()
_config_state["last"] = _config_state["saved"] if _config_state["path"] else None


def get_queue_dir_setting():
    p = get_prefs()
    if p is not None:
        try:
            value = (p.queue_dir or "").strip()
        except Exception:
            value = ""
        if value:
            return value
        return _config_state["saved"]
    scene = getattr(bpy.context, "scene", None)
    s = getattr(scene, "rta", None) if scene is not None else None
    if s is None:
        return ""
    try:
        return (s.queue_dir or "").strip()
    except Exception:
        return ""


def set_queue_dir_setting(value):
    value = normalize_dir(value)
    p = get_prefs()
    if p is not None:
        try:
            p.queue_dir = value
            return True
        except Exception:
            pass
    scene = getattr(bpy.context, "scene", None)
    s = getattr(scene, "rta", None) if scene is not None else None
    if s is None:
        return False
    try:
        s.queue_dir = value
        return True
    except Exception:
        return False


def current_blend_path():
    return bpy.data.filepath or ""


def get_queue_dir():
    custom = get_queue_dir_setting()
    if custom:
        return normalize_dir(custom)

    path = current_blend_path()
    if not path:
        return ""
    folder = os.path.dirname(os.path.abspath(path))
    if not folder:
        return ""
    if os.path.basename(folder).lower() == QUEUE_SUBDIR.lower():
        return folder
    return os.path.join(folder, QUEUE_SUBDIR)


def ensure_queue_dir(queue_dir):
    if not queue_dir:
        return "", "尚未指定渲染队列目录，请先点击「指定队列目录」"
    try:
        os.makedirs(queue_dir, exist_ok=True)
    except Exception as exc:
        return "", "创建队列目录失败：%s" % exc
    if not os.path.isdir(queue_dir):
        return "", "队列目录不可用：%s" % queue_dir
    return queue_dir, ""


def _system_dirs():
    keys = ("WINDIR", "SYSTEMROOT", "ProgramFiles", "ProgramFiles(x86)",
            "ProgramData", "APPDATA", "LOCALAPPDATA")
    items = []
    for key in keys:
        value = os.environ.get(key)
        if not value:
            continue
        try:
            items.append(os.path.normcase(os.path.abspath(value)))
        except Exception:
            continue
    return items


def unsafe_queue_dir_reason(queue_dir):
    if not queue_dir:
        return "队列目录为空"
    try:
        target = os.path.normcase(os.path.abspath(queue_dir))
    except Exception:
        return "队列目录路径非法"

    _drive, tail = os.path.splitdrive(target)
    if not tail.strip("\\/"):
        return "队列目录是磁盘根目录（%s）" % queue_dir

    try:
        home = os.path.normcase(os.path.abspath(os.path.expanduser("~")))
    except Exception:
        home = ""
    if home and target == home:
        return "队列目录就是用户主目录"

    # 最危险的一种误设：把「工程所在目录」当成队列目录。
    # 此时点「重置」或「删除其它工程」会把该目录下的工程文件当队列副本删掉，
    # 而且「当前打开的那个」还会因为保护被跳过，用户只看到其它工程凭空消失。
    current = bpy.data.filepath
    if current:
        try:
            current_dir = os.path.normcase(os.path.abspath(os.path.dirname(current)))
        except Exception:
            current_dir = ""
        if current_dir and target == current_dir:
            return "队列目录就是当前工程所在目录（重置/删除会误删同目录下的工程文件）"

    for path in _system_dirs():
        if target == path:
            return "队列目录是系统目录（%s）" % path
        if target.startswith(path + os.sep):
            return "队列目录位于系统目录下（%s）" % path
    return ""


def is_blend_backup(name):
    low = (name or "").lower()
    idx = low.rfind(".blend")
    if idx < 0:
        return False
    tail = low[idx + len(".blend"):]
    return bool(tail) and tail.isdigit()


def list_blend_backups(queue_dir):
    items = []
    if not queue_dir or not os.path.isdir(queue_dir):
        return items
    try:
        names = os.listdir(queue_dir)
    except Exception:
        return items
    for name in names:
        if not is_blend_backup(name):
            continue
        full = os.path.join(queue_dir, name)
        if os.path.isfile(full):
            items.append(name)
    items.sort()
    return items


def remove_blend_backups(queue_dir, blend_filename):
    if not queue_dir or not blend_filename:
        return 0
    stem = os.path.splitext(os.path.basename(blend_filename))[0]
    removed = 0
    for name in list_blend_backups(queue_dir):
        if os.path.splitext(name)[0] != stem:
            continue
        try:
            os.remove(os.path.join(queue_dir, name))
            removed += 1
        except Exception:
            pass
    return removed


_scan_cache = {"key": None, "stamp": 0.0, "entries": []}
SCAN_CACHE_TTL = 0.4


def _invalidate_scan_cache():
    _scan_cache["key"] = None
    _scan_cache["stamp"] = 0.0
    _scan_cache["entries"] = []


def scan_blend_files(queue_dir):
    """扫描队列目录下的 .blend（scandir + 短时缓存）。

    面板每次重绘都会走这里。旧实现对每个文件单独 os.stat，实测 120 个文件要
    200~450 ms，面板会明显卡顿；Windows 的目录枚举本身就带大小和修改时间，
    改用 os.scandir 后同样 120 个文件约 7 ms。再叠一层 0.4 秒缓存，
    增删文件由各操作符显式失效。
    """
    entries = []
    if not queue_dir or not os.path.isdir(queue_dir):
        return entries
    try:
        key = os.path.normcase(os.path.abspath(queue_dir))
    except Exception:
        key = queue_dir
    if _scan_cache["key"] == key and (time.monotonic() - _scan_cache["stamp"]) < SCAN_CACHE_TTL:
        return list(_scan_cache["entries"])
    try:
        with os.scandir(queue_dir) as it:
            for entry in it:
                name = entry.name
                if not name.lower().endswith(".blend"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                entries.append((stat.st_mtime, name, stat.st_size))
    except Exception:
        return entries
    entries.sort(key=lambda item: item[0], reverse=True)
    _scan_cache["key"] = key
    _scan_cache["stamp"] = time.monotonic()
    _scan_cache["entries"] = entries
    return list(entries)


def list_blend_files(queue_dir, limit=QUEUE_LIST_LIMIT):
    return [(name, human_size(size))
            for _mtime, name, size in scan_blend_files(queue_dir)[:limit]]


_order_cache = {"key": None, "names": []}


def queue_order_path(queue_dir):
    if not queue_dir:
        return ""
    return os.path.join(queue_dir, ORDER_FILENAME)


def _invalidate_order_cache():
    _order_cache["key"] = None
    _order_cache["names"] = []


def load_queue_order(queue_dir):
    path = queue_order_path(queue_dir)
    if not path or not os.path.isfile(path):
        return []
    try:
        stat = os.stat(path)
        key = (os.path.normcase(path), stat.st_mtime, stat.st_size)
    except Exception:
        key = None
    if key is not None and _order_cache["key"] == key:
        return list(_order_cache["names"])

    names = []
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:
        data = None
    raw = data.get("order") if isinstance(data, dict) else None
    if isinstance(raw, list):
        for name in raw:
            if isinstance(name, str) and name and os.path.basename(name) == name:
                if name not in names:
                    names.append(name)

    if key is not None:
        _order_cache["key"] = key
        _order_cache["names"] = names
    return list(names)


def managed_blend_names(queue_dir):
    """本插件「加入队列」时登记过的工程名。

    重置 / 删除其它工程只敢动这一批文件。旧实现按「目录里所有 .blend」删：
    把队列目录误设成「装着原工程的文件夹」（当前编辑的文件在别处时，
    「队列目录=当前工程目录」这道保护不会触发），点一下重置就把用户的原工程
    整个清空了 —— 实机复现过，两个原 .blend 被直接删除。

    不能拿 queue_order.json 当登记表：那份文件记的是「面板显示顺序」，
    扫描到的、手动拷进来的 .blend 也会被写进去（add_to_queue 里
    order_before = ordered_queue_names 就包含它们），用它判断会把用户文件
    也算成「本插件登记过」，照样误删（第二次实机复现）。所以另存一份只记
    「插件确实加过谁」的登记表。
    """
    path = _managed_path(queue_dir)
    names = _read_managed_file(queue_dir)
    if names is None:
        # 兼容旧队列目录（v1.7.0 之前没有登记表）：退回按顺序记录判断，
        # 这样老用户点「重置」仍然能清掉自己之前加入的副本。
        return set(load_queue_order(queue_dir))
    return names


def _managed_path(queue_dir):
    if not queue_dir or not os.path.isdir(queue_dir):
        return ""
    return os.path.join(queue_dir, MANAGED_FILENAME)


def _read_managed_file(queue_dir):
    """读登记表。文件不存在返回 None（与「存在但为空」区分开）。"""
    path = _managed_path(queue_dir)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return set(line.strip() for line in fp if line.strip())
    except Exception:
        return set()


def _write_managed(queue_dir, names):
    path = _managed_path(queue_dir)
    if not path:
        return False
    payload = "".join("%s\n" % n for n in sorted(set(names)) if n)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(payload)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def add_managed_name(queue_dir, name):
    # 注意：不能拿顺序记录来播种。顺序记录里混着「扫描到但没经插件加入」的文件，
    # 一播种它们就成了「登记过」，删除保护立刻失效（实机复现过）。
    names = _read_managed_file(queue_dir) or set()
    names.add(name)
    _write_managed(queue_dir, names)


def remove_managed_name(queue_dir, name):
    names = _read_managed_file(queue_dir)
    if names is None or name not in names:
        return
    names.discard(name)
    _write_managed(queue_dir, names)


def managed_blend_list(queue_dir):
    """已登记且确实存在于队列目录的工程名（保持顺序记录里的先后）。"""
    if not queue_dir or not os.path.isdir(queue_dir):
        return []
    try:
        existing = set(n for n in os.listdir(queue_dir) if n.lower().endswith(".blend"))
    except Exception:
        return []
    return [name for name in load_queue_order(queue_dir) if name in existing]


def save_queue_order(queue_dir, names):
    path = queue_order_path(queue_dir)
    if not path:
        return False
    payload = {"version": 1, "order": [str(n) for n in names if n]}
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False
    finally:
        _invalidate_order_cache()
    return True


def ordered_queue_entries(queue_dir):
    entries = scan_blend_files(queue_dir)
    if not entries:
        return []
    by_name = {}
    for item in entries:
        by_name[item[1]] = item

    result, used = [], set()
    for name in load_queue_order(queue_dir):
        item = by_name.get(name)
        if item is None:
            continue
        result.append(item)
        used.add(name)

    rest = [item for item in entries if item[1] not in used]
    rest.sort(key=lambda it: it[1].lower())
    result.extend(rest)
    return result


def ordered_queue_names(queue_dir):
    return [item[1] for item in ordered_queue_entries(queue_dir)]


def queue_current_entry(scene):
    s = getattr(scene, "rta", None)
    queue_dir = get_queue_dir()
    if s is None or not queue_dir or not os.path.isdir(queue_dir):
        return ""
    # 顺序很重要：先认「真正打开的文件」，再看「最近加入」。
    # 旧实现把 queue_current 放在最前，于是「添加 A → 改个名字又添加一次」之后，
    # queue_current 指向新名字，「删除其它工程」会保留错的对象、删掉 A 的副本。
    candidates = []
    if bpy.data.filepath:
        candidates.append(os.path.basename(bpy.data.filepath))
    candidates.append(s.queue_current)
    if s.last_saved_path:
        candidates.append(os.path.basename(s.last_saved_path))
    for name in candidates:
        if name and os.path.isfile(os.path.join(queue_dir, name)):
            return name
    return ""


def guard_blend_target(queue_dir, filename):
    if not filename or not filename.lower().endswith(".blend"):
        return "", "只能操作 .blend 文件"
    if os.path.basename(filename) != filename:
        return "", "非法文件名"
    if not queue_dir or not os.path.isdir(queue_dir):
        return "", "队列目录不可用"
    target = os.path.abspath(os.path.join(queue_dir, filename))
    if os.path.normcase(os.path.dirname(target)) != os.path.normcase(os.path.abspath(queue_dir)):
        return "", "目标不在队列目录内"
    if not os.path.isfile(target):
        return "", "文件不存在：%s" % filename
    current = bpy.data.filepath
    if current and os.path.normcase(os.path.abspath(current)) == os.path.normcase(target):
        return "", "该文件正是当前正在编辑的工程，已跳过"
    return target, ""


def queue_bat_path(queue_dir):
    if not queue_dir:
        return ""
    return os.path.join(queue_dir, BAT_NAME)


def effective_resolution(scene):
    """把「分辨率 × 百分比」折算成真实像素尺寸（Blender 内部就是这么算的）。"""
    try:
        r = scene.render
        pct = float(r.resolution_percentage)
        return (int(round(r.resolution_x * pct / 100.0)),
                int(round(r.resolution_y * pct / 100.0)))
    except Exception:
        return 0, 0


def blocking_render_problem(scene):
    """返回「必然一帧都渲染不出来」的原因；没有这类问题就返回空串。

    这是本次修复的关键之一。Blender 后台渲染失败时退出码仍然是 0
    （实测 3.6 报「图像过小」之后 %errorlevel% 依然是 0），命令脚本根本无法
    靠退出码分辨成败；而分辨率被百分比压成 0 像素时，Blender 每帧都报
    「图像过小」、一个文件都不写，窗口一闪就关，表现就是「点了渲染什么都没发生」。
    所以把这一条前移到「加入队列」时拦下，用户当场就能看到真实原因。
    """
    x, y = effective_resolution(scene)
    if x < 1 or y < 1:
        r = scene.render
        return ("有效分辨率是 %d×%d（%d×%d 的 %d%%），Blender 会报「图像过小」，"
                "一帧都渲染不出来；请把「输出属性 > 格式 > 分辨率百分比」调回 100%%"
                % (x, y, r.resolution_x, r.resolution_y, r.resolution_percentage))
    return ""


def scene_render_warning(scene):
    """不致命、但很可能让后台渲染直接失败的情况。"""
    try:
        if scene.camera is None:
            return "当前场景没有设置相机，后台渲染通常无法开始"
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------
# 逐工程耗时记录（render_times.txt）
#
# 格式刻意做成「一行一条、名字与秒数用竖线隔开、整体加引号」：
#   #RenderHelper render times v1 cp=gbk
#   "模型A.blend|412"
# 为什么不用 JSON：往 JSON 里追加一行会破坏结构，而批处理不会解析 JSON。
# 为什么用竖线而不是逗号/分号：Windows 文件名里不允许出现 | 和 "，所以
# 这两个符号永远不会和名字本身撞车。为什么要加引号：echo "a&b|12" 里的
# & 被引号保护住了，否则 cmd 会把它当成命令分隔符执行掉。
# --------------------------------------------------------------------------

_times_cache = {"key": None, "map": {}}


def _times_path(queue_dir):
    if not queue_dir:
        return ""
    return os.path.join(queue_dir, TIMES_FILENAME)


def _times_cache_key(path):
    try:
        stat = os.stat(path)
        return (os.path.normcase(path), stat.st_mtime, stat.st_size)
    except Exception:
        return None


def _invalidate_times_cache():
    _times_cache["key"] = None
    _times_cache["map"] = {}


def _times_header_codec(path):
    """从首行声明里读出编码（cp=gbk / cp=utf-8）。读不到就返回空串。"""
    try:
        with open(path, "rb") as fp:
            head = fp.readline()
    except Exception:
        return ""
    return _times_header_codec_from_bytes(head)


def _times_decode(raw):
    """按「首行声明的编码 → utf-8 → gbk」的顺序解码，都不行就拉丁兜底。"""
    order = []
    declared = ""
    try:
        declared = _times_header_codec_from_bytes(raw)
    except Exception:
        declared = ""
    if declared in TIMES_CODECS:
        order.append(declared)
    for codec in TIMES_CODECS:
        if codec not in order:
            order.append(codec)
    for codec in order:
        try:
            return raw.decode(codec)
        except Exception:
            continue
    return raw.decode("latin-1", "replace")


def _times_header_codec_from_bytes(raw):
    head = raw.split(b"\r\n", 1)[0].split(b"\n", 1)[0]
    text = head.decode("ascii", "ignore").lower()
    pos = text.find("cp=")
    if pos < 0:
        return ""
    rest = text[pos + 3:].strip()
    if not rest:
        return ""
    codec = rest.split()[0]
    return codec if codec in TIMES_CODECS else ""


def read_render_times(queue_dir):
    """读取「工程名 → 秒数」。重复行以最后一行为准；坏行直接跳过。"""
    path = _times_path(queue_dir)
    if not path or not os.path.isfile(path):
        return {}
    key = _times_cache_key(path)
    if key is not None and _times_cache["key"] == key:
        return dict(_times_cache["map"])
    try:
        with open(path, "rb") as fp:
            raw = fp.read()
    except Exception:
        return {}
    result = {}
    for line in _times_decode(raw).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) >= 2 and line[0] == '"' and line[-1] == '"':
            line = line[1:-1]
        if "|" not in line:
            continue
        name, _sep, value = line.rpartition("|")
        name = name.strip()
        if not name:
            continue
        try:
            seconds = int(round(float(value.strip())))
        except Exception:
            continue
        if seconds > 0:
            result[name] = seconds
    if key is not None:
        _times_cache["key"] = key
        _times_cache["map"] = result
    return dict(result)


def write_render_times(queue_dir, mapping, codec="gbk"):
    """整份重写耗时记录（去重、限量、按指定编码落盘）。"""
    path = _times_path(queue_dir)
    if not path:
        return False
    if codec not in TIMES_CODECS:
        codec = "gbk"
    items = list(mapping.items())
    if len(items) > TIMES_LIMIT:
        items = items[-TIMES_LIMIT:]
    rows = ["%s cp=%s" % (TIMES_HEADER, codec)]
    for name, seconds in items:
        name = (name or "").strip()
        if not name or "|" in name:
            continue
        try:
            seconds = int(seconds)
        except Exception:
            continue
        if seconds <= 0:
            continue
        row = '"%s|%d"' % (name, seconds)
        try:
            row.encode(codec)
        except Exception:
            # 这个编码写不了的名字直接丢掉：留半条坏行会让整份记录解不出来
            continue
        rows.append(row)
    text = "\r\n".join(rows) + "\r\n"
    try:
        data = text.encode(codec)
    except Exception:
        return False
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as fp:
            fp.write(data)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False
    finally:
        _invalidate_times_cache()
    return True


def sync_render_times(queue_dir, codec):
    """保证耗时记录的编码与刚写出的 BAT 一致，否则下次会读成乱码名字。

    BAT 用哪个代码页追加，记录就必须用哪个编码；切换编码（例如这次用了
    UTF-8 回退路径）时先按旧编码解出来，再按新编码重写一遍。
    """
    path = _times_path(queue_dir)
    if not path or codec not in TIMES_CODECS:
        return False
    if os.path.isfile(path) and _times_header_codec(path) == codec:
        return True
    return write_render_times(queue_dir, read_render_times(queue_dir), codec)


def estimate_render_seconds(names, times):
    """给出与 names 等长的预估秒数。

    有记录的按记录，没记录的按「已知项的平均值」——不然新加进队列的工程
    会让总预估凭空少一截，剩下时间越跑越不准。
    """
    names = list(names or [])
    if not names:
        return []
    known = [times[name] for name in names if name in times and times[name] > 0]
    if not known:
        return [0] * len(names)
    average = int(round(sum(known) / float(len(known))))
    result = []
    for name in names:
        value = times.get(name, 0)
        result.append(value if value > 0 else average)
    return result


def queue_time_estimate(queue_dir, names):
    """返回 (预估总秒数, 是否有历史记录)。"""
    times = read_render_times(queue_dir)
    est = estimate_render_seconds(names, times)
    if not est or not any(est):
        return 0, False
    return sum(est), True


def list_bat_files(queue_dir):
    items = []
    if not queue_dir or not os.path.isdir(queue_dir):
        return items
    try:
        names = os.listdir(queue_dir)
    except Exception:
        return items
    for name in names:
        if not name.lower().endswith(BAT_EXT):
            continue
        full = os.path.join(queue_dir, name)
        if os.path.isfile(full):
            items.append(full)
    items.sort(key=lambda p: p.lower())
    return items


def is_own_bat(path):
    try:
        with open(path, "rb") as fp:
            head = fp.read(512)
    except Exception:
        return False
    if not head:
        return False
    try:
        text = head.decode("latin-1", "ignore")
    except Exception:
        return False
    return BAT_MARKER in text


def purge_bat_files(queue_dir, exclude=()):
    deleted, failed = [], []
    if not queue_dir or not os.path.isdir(queue_dir):
        return deleted, failed
    skip = set()
    for path in exclude or ():
        if path:
            skip.add(os.path.normcase(os.path.abspath(path)))
    for full in list_bat_files(queue_dir):
        if os.path.normcase(os.path.abspath(full)) in skip:
            continue
        name = os.path.basename(full)
        # 只删带本插件标记的脚本。旧实现还把「文件名等于 render_queue.bat」一律
        # 视为自己的，用户自己写的同名脚本会被无声删掉。
        if not is_own_bat(full):
            continue
        try:
            os.remove(full)
            deleted.append(name)
        except Exception:
            failed.append(name)
    return deleted, failed


def purge_note(removed, busy):
    parts = []
    if removed:
        parts.append("已清理 %d 个旧脚本" % len(removed))
    if busy:
        parts.append("%d 个旧脚本被占用未删除" % len(busy))
    if not parts:
        return ""
    return "，".join(parts) + "；"


def blender_executable():
    exe = ""
    try:
        exe = bpy.app.binary_path or ""
    except Exception:
        exe = ""
    return exe or "blender.exe"


def _bat_quote(name):
    """给 cmd 用的名字：整体加引号，并把 % 写成 %% 以便原样输出。

    echo / REM 行里的 & | < > ^ 只要在引号内就是普通字符，而 % 连引号也挡不住
    （cmd 仍会展开 %VAR%），所以 % 必须按批处理语法写成 %% —— 打印出来还是 %。
    Windows 文件名里不可能有双引号，整体加引号不会破坏任何合法名字。
    """
    return '"%s"' % str(name).replace("%", "%%")


def _short_ascii_path(path):
    """取 8.3 短路径（纯 ASCII）。非 Windows 或 8.3 被关闭时返回空串。

    cmd 解析批处理时按字节偏移续读，一旦在文件中途切换代码页，多字节字符
    恰好跨越读块边界就会被劈开，随机打印一行「'1' 不是内部或外部命令」。
    实测同一份脚本只要前后挪动几十字节，报错就消失——说明这是解析器的位置
    问题，靠调整内容治不好。改用纯 ASCII 短名后根本不需要切代码页。
    """
    if not path:
        return ""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
    except Exception:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        length = kernel32.GetShortPathNameW(str(path), buf, 1024)
        short = buf.value if 0 < length < 1024 else ""
        if not short:
            return ""
        short.encode("ascii")
        return os.path.normpath(short)
    except Exception:
        return ""


# 用 PowerShell 取「当天 0 点起的秒数」。
#
# 为什么不用 %TIME%：它受区域设置影响（12 小时制会带 AM/PM，小时会差 12），
# 而且跨零点会回绕。为什么不用 Windows 纪元秒：set /a 只有 32 位，纪元秒
# （约 1.8e9，再往上算就会溢出）没法参与运算，而「当天秒数」永远小于 86400。
# 为什么只取一次而不在每秒的循环里反复调用：每次调用都要启动一个进程（约
# 0.2~0.4 秒），倒计时里逐秒调用会明显拖慢节奏。所以倒计时只做减法，
# 只在每个工程开始/结束时取两次真实时间。
_PS_CLOCK_LINE = (
    'for /f "delims=" %%t in (\'powershell -NoProfile -NonInteractive '
    '-Command "[int64]([datetime]::Now.TimeOfDay.TotalSeconds)" 2^>nul\') '
    'do set "RTA_NOW=%%t"'
)


def _bat_text(blender_exe, shutdown_after, names=None, codepage=936, labels=None,
              estimates=None, use_stats=True, compact=False, use_watch=True):
    """生成整份渲染脚本。

    names      : 要渲染的 .blend 文件名（按面板顺序）
    labels     : 注释里显示的名字（用 8.3 短名时代替真实名字，可为空串）
    estimates  : 与 names 等长的预估秒数；全 0 表示没有历史记录
    use_stats  : 是否把本次耗时写进 render_times.txt（用短名时跳过，免得记错名字）
    compact    : 简洁模式。Blender 的完整输出重定向进 render_blender.log 不显示，
                 屏幕上只留逐帧监视器写的一行概况
    use_watch  : 是否用监视器脚本（render_watch.py）。为 False 时退回内联表达式，
                 此时即使 compact 也拿不到逐帧概况，只能保留工程级汇总
    """
    names = [n for n in (names or []) if n]
    if labels is None:
        labels = list(names)
    else:
        labels = list(labels)
    est = []
    for value in (estimates or []):
        try:
            value = int(value)
        except Exception:
            value = 0
        est.append(value if value > 0 else 0)
    while len(est) < len(names):
        est.append(0)

    total = len(names)
    sum_all = sum(est[:total])
    has_est = sum_all > 0
    avg_est = int(round(sum_all / float(total))) if total else 0

    # 面板要列出整条队列：名字与预估在生成脚本时就已经确定，一次性塞进环境
    # 变量，监视器进程就不必在渲染过程中读文件（每次 I/O 都比这点文本贵）。
    env_names = [str(n).replace("%", "%%") for n in names][:PANEL_ENV_LIMIT]
    queue_env = "|".join(env_names)
    est_env = "|".join(str(v) for v in est[:len(env_names)])

    lines = []
    add = lines.append

    add("@echo off")
    add("chcp %d >nul" % codepage)
    # 切完代码页后必须让 cmd 重新从第 0 字节解析，否则它会沿用按旧代码页
    # 算出的读位置继续往后读：多字节字符一旦跨过读块边界就被劈成两半，
    # 于是随机多打印一行「'1' 不是内部或外部命令」（脚本内容完全无关，
    # 实测前后挪动几十字节报错就消失）。这里用 goto 跳到文件头重跑一次，
    # 第二次的 cmd 从一开始就是新代码页，不存在中途切换。
    # 用 goto 而不是 if(...) 块：路径里带「)」时块解析会被截断，
    # 而 --python-expr 的表达式里天然带括号，整段必须避免落在 () 块内。
    add("if not defined %s goto :rta_cp_reparse" % BAT_CP_GUARD)
    add("goto :rta_body")
    add(":rta_cp_reparse")
    add("set %s=1" % BAT_CP_GUARD)
    add('cmd /c call "%~f0"')
    add("exit /b")
    add(":rta_body")
    add("@REM %s - 由 Blender 插件「渲染助手」自动生成，可删除" % BAT_MARKER)
    add("setlocal EnableExtensions")
    add('cd /d "%~dp0"')
    # 外部命令一律走 System32 绝对路径：装了 Git / MSYS2 / Cygwin 的机器，PATH 里
    # 可能先命中的是它们自带的同名程序。找不到就退回裸名字，至少不至于整份脚本失效。
    add('if not defined SystemRoot set "SystemRoot=C:\\Windows"')
    add('set "RTA_SYS=%SystemRoot%\\System32"')
    add('set "RTA_EXE_SHUTDOWN=%RTA_SYS%\\shutdown.exe"')
    add('if not exist "%RTA_EXE_SHUTDOWN%" set "RTA_EXE_SHUTDOWN=shutdown"')
    # 关机倒计时的 PowerShell 与它要跑的脚本。v1.7.7 起倒计时不再用 timeout.exe：
    # 它被按键打断时的退出码不可靠，正是「按任意键取消失效」的根源（见倒计时段落）。
    add('set "RTA_PS=%RTA_SYS%\\WindowsPowerShell\\v1.0\\powershell.exe"')
    add('if not exist "%RTA_PS%" set "RTA_PS=powershell"')
    add('set "RTA_SHD=%~dp0{0}"'.format(SHUTDOWN_FILENAME))
    add('set "RTA_STATUS=%~dp0{0}"'.format(STATUS_FILENAME))
    add('set "RTA_LOG=%~dp0{0}"'.format(LOG_FILENAME))
    add('set "RTA_TIMES=%~dp0{0}"'.format(TIMES_FILENAME))
    # 逐帧监视器用的路径与开关，一次性设好；每个工程只改 RTA_PROJ / RTA_DONE / RTA_TAIL
    add('set "RTA_WATCH=%~dp0{0}"'.format(WATCH_FILENAME))
    add('set "RTA_RAW=%~dp0{0}"'.format(RAW_FILENAME))
    add('set "RTA_PROGRESS=%~dp0{0}"'.format(PROGRESS_FILENAME))
    add('set "RTA_MODE=%s"' % ("compact" if compact else "detail"))
    add('set "RTA_PROJ="')
    add('set "RTA_DONE=0"')
    add('set "RTA_TAIL=0"')
    add('set /a RTA_TOTAL=%d' % total)
    add('set /a RTA_OK=0')
    add('set /a RTA_FAIL=0')
    add('set "RTA_FAILED="')
    add('set "RTA_INDEX=0"')
    add('set "RTA_FAILIDX="')
    add('set "RTA_FAILNOTE="')
    add('set "RTA_SPENTS="')
    add('set "RTA_QUEUE=%s"' % queue_env)
    add('set "RTA_EST=%s"' % est_env)
    add('set /a RTA_SHUTDOWN=%d' % (1 if shutdown_after else 0))
    add('set /a RTA_DELAY=%d' % SHUTDOWN_SECONDS)
    add('set /a RTA_DT=0')
    add('set "RTA_NOW=0"')
    add('set "RTA_START=0"')
    add('set "RTA_ELAPSED=0"')
    add('set "RTA_SPENT=0"')
    add('set "RTA_CLOCK_OK=0"')
    add('set "RTA_TXT="')
    add('set "RTA_LINE="')
    add('set "RTA_HHMM=--:--"')
    add('set "RTA_SPENT_TXT="')
    add('set "RTA_USED_TXT="')
    add('set "RTA_ALL_TXT="')
    # 下面这些会被 if 直接比较。cmd 的 if 一旦拿到空值就会整行报语法错误
    # （「此时不应有 …」），所以先全部预置成 0 —— 漏掉任何一处赋值也只是算错，
    # 而不是让整份脚本停下来。
    add('set "RTA_REMAIN=0"')
    add('set "RTA_ETA=0"')
    add('set "RTA_SCALE=100"')
    add('set "RTA_P_BEFORE=0"')
    add('set "RTA_P_FROM=0"')
    add('set "RTA_P_DONE=0"')
    add('set "RTA_P_LEFT=0"')
    add('set "RTA_KT0=0"')
    add("call :rta_start")

    if compact and use_watch:
        # 面板模式：整块窗口交给监视器绘制。这里只打一行「正在启动」，
        # 面板第一次绘制就从第 0 行开始把它覆盖掉，不会留残影。
        add("echo   正在启动 Blender，概况面板随后出现 ...")
    else:
        # 详细模式：标题下只画一条细线，不再用两条「====」把几行信息夹成三明治
        add("echo   渲染助手 · 批量渲染队列")
        add("echo ------------------------------------------------------------")
        add("echo   工程数量 : %d" % total)
        if has_est:
            add("echo   预计耗时 : 约 %s（依据以往渲染记录）" % format_seconds(sum_all))
        else:
            add("echo   预计耗时 : 暂无记录，完成第 1 个工程后自动估算")
        add('echo   队列目录 : "%~dp0"')
        add("echo   开始时间 : %RTA_HHMM%")
        if compact:
            add("echo   显示模式 : 简洁（监视器脚本不可用，逐帧概况停用）")
        else:
            add("echo   显示模式 : 详细 · 显示 Blender 逐帧输出")
        add("echo.")
        add("echo   进度以「工程」为单位刷新：每跑完一个，总进度与剩余时间都会更新")
        add("echo.")
    add(f'>>"%RTA_LOG%" echo ===== 渲染助手 开始 共 {total} 个工程 =====')

    if not total:
        add("echo 队列里没有工程，脚本无事可做。")

    for index, name in enumerate(names, 1):
        done = index - 1
        left = total - done
        percent = int(round(100.0 * done / total)) if total else 0
        if done and percent < 1:
            percent = 1
        bar = progress_bar(done, total)
        item_est = est[index - 1]
        sum_before = sum(est[:index - 1])
        sum_from = sum(est[index - 1:total])
        label = labels[index - 1] if index - 1 < len(labels) else ""
        quoted = _bat_quote(name)
        # 失败清单里只用名字本身（不要引号），整体在 echo 时再加引号保护
        plain = str(name).replace("%", "%%")

        add("@REM [%d/%d] %s" % (index, total, _bat_quote(label or name)))
        add("call :rta_now")
        add('set "RTA_T0=%RTA_NOW%"')
        add("call :rta_delta %RTA_START% %RTA_NOW%")
        add('set "RTA_ELAPSED=%RTA_DT%"')
        add('set "RTA_P_BEFORE=%d"' % sum_before)
        add('set "RTA_P_FROM=%d"' % sum_from)
        add('set "RTA_P_DONE=%d"' % done)
        add('set "RTA_P_LEFT=%d"' % left)
        # 监视器按帧报告，需要知道：这是第几个工程、后续工程的历史预估总量
        add('set "RTA_PROJ=%s"' % plain)
        add('set /a RTA_DONE=%d' % done)
        add('set /a RTA_TAIL=%d' % sum(est[index:total]))
        add('set /a RTA_INDEX=%d' % index)
        # 失败提示只给「紧挨着的下一个工程」看，开始一个新工程就先清掉
        add('set "RTA_FAILNOTE="')
        if compact and use_watch:
            # 面板模式：不再往窗口 echo 开始行 —— 面板的队列表格本身就标着
            # 「第几项 / 共几项」，多写一行只会把面板顶下去。
            pass
        else:
            add("call :rta_plan")
            add("echo.")
            add("echo ------------------------------------------------------------")
            add(f"echo   [{index}/{total}]  已完成 {done} 个 · 总进度 {percent}%%  [{bar}]")
            add("echo   工程 : %s" % quoted)
            if item_est > 0:
                add("echo   预计 : 约 %s（以往记录）" % format_seconds(item_est))
            elif has_est:
                add("echo   预计 : 约 %s（同类平均）" % format_seconds(avg_est))
            else:
                add("echo   预计 : 暂无记录")
            if left > 0:
                add("call :rta_show_plan")
            else:
                add("call :rta_show_used")
            add("echo.")
            # 结尾不再补一条横线：下一块工程开头的「空行 + 横线」已经把它隔开了，
            # 每块两条线会让 20 个工程的窗口变成一片横线森林。
        add("title 渲染助手 [%d/%d] 渲染中" % (index, total))
        # 先删哨兵：渲染成功才会重新写出来，用它的存在与否判定真实结果
        add('if exist "%RTA_STATUS%" del "%RTA_STATUS%"')
        # 详细模式保持原实现（内联表达式）：勾掉这个开关就等于回到 1.6.x 的行为，
        # 不多引一个脚本文件，出错面最小。只有简洁模式才换成监视器脚本。
        if compact and use_watch:
            cmd = '"{0}" -b {1} --python "%RTA_WATCH%"'.format(blender_exe, quoted)
        else:
            cmd = '"{0}" -b {1} --python-expr "{2}"'.format(
                blender_exe, quoted, RENDER_EXPR)
        if compact and use_watch:
            # stdout 与 stderr 全部重定向进日志，两个原因：
            #  1) stdout 是 Blender 的逐帧刷屏（实测 310 行），藏掉它才是「隐藏跑码」；
            #  2) 渲染失败时 Python 会把 Traceback 打到 stderr。面板占住了窗口顶部，
            #     这些行会直接糊在面板下方，并在收尾汇总右侧留下半行残影（实测），
            #     而日志里只剩 stdout，失败原因一个字都没留下。合并进日志后
            #     面板保持干净，下面的 findstr 也才真能抓到原因。
            # 监视器不受影响：它的面板走 CONOUT$，从不依赖 std 句柄。
            # 覆盖写：每次只留当前工程的输出，日志不会无限长大。
            cmd += ' >"%RTA_RAW%" 2>&1'
        add(cmd)
        add("call :rta_now")
        add("call :rta_delta %RTA_T0% %RTA_NOW%")
        add('set "RTA_SPENT=%RTA_DT%"')
        add("call :rta_stamp_item")
        add('if not exist "%RTA_STATUS%" goto :rta_fail_{0}'.format(index))
        add("set /a RTA_OK+=1")
        if use_stats:
            add(f'>>"%RTA_TIMES%" echo "{plain}|%RTA_SPENT%"')
        add('>>"%RTA_LOG%" echo [%date% %time%] [{0}/{1}] 完成 {2}（用时 %RTA_SPENT_TXT%）'.format(
            index, total, quoted))
        if compact and use_watch:
            # 面板按「每工程实际用时」显示已完成的项，记下来给下一个工程的面板用
            add('set "RTA_SPENTS=%RTA_SPENTS%|%RTA_SPENT%"')
        else:
            add("echo   [ok] 完成 · 本工程 %RTA_SPENT_TXT% · 总已用 %RTA_USED_TXT%")
        add("title 渲染助手 [%d/%d] 完成" % (index, total))
        add("goto :rta_next_{0}".format(index))
        add(":rta_fail_{0}".format(index))
        add("set /a RTA_FAIL+=1")
        add(f'set "RTA_FAILED=%RTA_FAILED% [{index}/{total}] {plain}"')
        if use_stats:
            add(f'>>"%RTA_TIMES%" echo "{plain}|%RTA_SPENT%"')
        add('>>"%RTA_LOG%" echo [%date% %time%] [{0}/{1}] 失败 {2}（用时 %RTA_SPENT_TXT%）'.format(
            index, total, quoted))
        if compact and use_watch:
            # 面板模式：失败状态由面板显示（下一工程的面板会带出这一条），
            # 具体原因写进日志 —— 往窗口 echo 会把面板顶上去、还会滚动窗口。
            add('set "RTA_FAILNOTE=[%d/%d] %s"' % (index, total, plain))
            add('set "RTA_FAILIDX=%%RTA_FAILIDX%% %d"' % index)
            add('set "RTA_SPENTS=%RTA_SPENTS%|%RTA_SPENT%"')
            add('>>"%RTA_LOG%" echo --- 失败原因（简要，完整输出见上方重定向内容）---')
            # Blender 把报错按 UTF-8 写进重定向文件，而本脚本与日志都是 GBK。
            # 直接用 findstr 拷字节，中文报错在日志里就是「閿欒: 鏃犳硶娓叉煋」
            # （实测）；Get-Content -Encoding UTF8 读出来再交给 cmd 写盘，才会
            # 落成 GBK 正常字样。只在失败时走这条，多花的几百毫秒与渲染无关。
            add('powershell -NoProfile -NonInteractive -Command "'
                'Get-Content -LiteralPath $env:RTA_RAW -Encoding UTF8 '
                "| Select-String -Pattern 'Error','error:','Traceback','Cannot' "
                '| Select-Object -First 6 | ForEach-Object { $_.Line }" '
                '>>"%RTA_LOG%" 2>nul')
            add('if errorlevel 1 "%RTA_SYS%\\findstr.exe" /C:"Error" /C:"Traceback" '
                '/C:"Cannot" "%RTA_RAW%" >>"%RTA_LOG%" 2>nul')
        else:
            add("echo   [!] 失败 · 本工程 %RTA_SPENT_TXT% · 总已用 %RTA_USED_TXT%")
            if compact:
                # 简洁模式把 Blender 的输出藏起来了，失败时必须补一段原因，
                # 否则用户只看到「失败」两个字无从下手。
                add('if exist "%RTA_RAW%" "%RTA_SYS%\\findstr.exe" '
                    '/C:"Error" /C:"error:" /C:"Traceback" /C:"Cannot" "%RTA_RAW%"')
                add("if errorlevel 1 echo       输出文件里没有错误行，原因见上方")
                add("echo       完整输出：%RTA_RAW%，继续下一个工程")
            else:
                add("echo       原因见上方 Blender 输出，继续下一个工程")
        add(":rta_next_{0}".format(index))

    add("echo.")
    add("call :rta_now")
    add("call :rta_delta %RTA_START% %RTA_NOW%")
    add("call :rta_clock %RTA_DT%")
    add('set "RTA_ALL_TXT=%RTA_TXT%"')
    add("title 渲染助手 已结束")
    # 一条细线同时当「面板到此为止」的边界与汇总块的抬头；
    # 成功/失败两条分支各自只打一行纯文本，不再用「=====」把短句夹起来。
    add("echo ------------------------------------------------------------")
    add('if "%RTA_FAIL%"=="0" goto :rta_sum_ok')
    add("echo   渲染结束 · 成功 %RTA_OK% 个 · 失败 %RTA_FAIL% 个")
    add('echo "失败清单：%RTA_FAILED%"')
    add("echo   总耗时：%RTA_ALL_TXT%")
    add("echo   常见原因：场景没有相机；分辨率×分辨率百分比 得到 0 像素；输出路径不可写；显卡或渲染引擎报错。")
    add("echo   详细记录：%RTA_LOG%")
    add("goto :rta_sum_done")
    add(":rta_sum_ok")
    add("echo   全部完成 · 共 %RTA_OK% 个工程 · 总耗时 %RTA_ALL_TXT%")
    add(":rta_sum_done")
    add('>>"%RTA_LOG%" echo [%date% %time%] ===== 结束 成功 %RTA_OK% 失败 %RTA_FAIL% 总耗时 %RTA_ALL_TXT% =====')
    add("echo.")
    # 不关机时必须停一下：否则 os.startfile 起的窗口会随脚本结束立刻消失，
    # 用户连「到底跑完没有、哪个失败了」都看不到。
    add('if "%RTA_SHUTDOWN%"=="0" goto :rta_hold')
    add('if "%RTA_FAIL%"=="0" goto :rta_shutdown')
    add(":rta_hold")
    add('if "%RTA_SHUTDOWN%"=="1" echo 本次有工程失败，已跳过自动关机（避免关机后无从排查）。')
    add("echo 按任意键关闭本窗口。")
    add("pause >nul")
    add("goto :rta_end")
    add(":rta_shutdown")
    add("call :rta_shutdown_run")
    add(":rta_end")
    add("exit /b 0")

    add("@REM ==================== 内部子程序 ====================")
    add("")
    # ---- 起始时间 ----
    add(":rta_start")
    add("call :rta_now")
    add('set "RTA_START=%RTA_NOW%"')
    add('set "RTA_CLOCK_OK=0"')
    add('if not "%RTA_NOW%"=="0" set "RTA_CLOCK_OK=1"')
    add("call :rta_tod %RTA_NOW%")
    add("exit /b")
    add("")
    # ---- 取时间 ----
    add(":rta_now")
    add('set "RTA_NOW=0"')
    add('if "%RTA_CLOCK%"=="local" goto :rta_now_local')
    add(_PS_CLOCK_LINE)
    add('if "%RTA_NOW%"=="0" goto :rta_now_local')
    add('set "RTA_CLOCK=ps"')
    add("if %RTA_NOW% GTR 86399 set \"RTA_NOW=0\"")
    add("exit /b")
    add(":rta_now_local")
    add('set "RTA_CLOCK=local"')
    add('set "RTA_NOW=0"')
    add('for /f "tokens=1,2,3 delims=:., " %%a in ("%TIME%") do call :rta_hms_parse %%a %%b %%c')
    add("exit /b")
    add("")
    add(":rta_hms_parse")
    add('set "RTA_NOW=0"')
    add('if "%1"=="" exit /b')
    add('if "%2"=="" exit /b')
    add('if "%3"=="" exit /b')
    add("call :rta_pad2 %1")
    add('set "RTA_PH=%RTA_P2%"')
    add("call :rta_pad2 %2")
    add('set "RTA_PM=%RTA_P2%"')
    add("call :rta_pad2 %3")
    add('set "RTA_PS=%RTA_P2%"')
    add("set /a RTA_H=1%RTA_PH%-100")
    add("set /a RTA_M=1%RTA_PM%-100")
    add("set /a RTA_S=1%RTA_PS%-100")
    add("if %RTA_H% LSS 0 exit /b")
    add("if %RTA_H% GTR 23 exit /b")
    add("if %RTA_M% LSS 0 exit /b")
    add("if %RTA_M% GTR 59 exit /b")
    add("if %RTA_S% LSS 0 exit /b")
    add("if %RTA_S% GTR 59 exit /b")
    add("set /a RTA_NOW=RTA_H*3600+RTA_M*60+RTA_S")
    add("exit /b")
    add("")
    add(":rta_pad2")
    add('set "RTA_P2=%1"')
    add('if "%RTA_P2%"=="" set "RTA_P2=00"')
    add('if "%RTA_P2:~1,1%"=="" set "RTA_P2=0%RTA_P2%"')
    add("exit /b")
    add("")
    # ---- 时间差（处理跨零点）----
    add(":rta_delta")
    add('set "RTA_DT=0"')
    add('if "%1"=="" exit /b')
    add('if "%2"=="" exit /b')
    add('if "%1"=="0" exit /b')
    add('if "%2"=="0" exit /b')
    add("set /a RTA_DT=%2-%1")
    add("if %RTA_DT% LSS 0 set /a RTA_DT+=86400")
    add("if %RTA_DT% LSS 0 set \"RTA_DT=0\"")
    add("if %RTA_DT% GTR 86400 set \"RTA_DT=0\"")
    add("exit /b")
    add("")
    # ---- 时刻（HH:MM）----
    add(":rta_tod")
    add('set "RTA_HHMM=--:--"')
    add('if "%1"=="" exit /b')
    add('if "%1"=="0" exit /b')
    add("set /a RTA_TH=%1/3600")
    add("set /a RTA_TM=(%1-RTA_TH*3600)/60")
    add('if %RTA_TH% LSS 10 (set "RTA_SHH=0%RTA_TH%") else (set "RTA_SHH=%RTA_TH%")')
    add('if %RTA_TM% LSS 10 (set "RTA_SMM=0%RTA_TM%") else (set "RTA_SMM=%RTA_TM%")')
    add('set "RTA_HHMM=%RTA_SHH%:%RTA_SMM%"')
    add("exit /b")
    add("")
    # ---- 时长（HH:MM:SS）----
    add(":rta_clock")
    add('set "RTA_TXT=未知"')
    add('if "%RTA_CLOCK_OK%"=="0" exit /b')
    add('if "%1"=="" exit /b')
    add("set /a RTA_C=%1")
    add("if %RTA_C% LSS 0 exit /b")
    add("set /a RTA_CH=RTA_C/3600")
    add("set /a RTA_CM=(RTA_C-RTA_CH*3600)/60")
    add("set /a RTA_CS=RTA_C-RTA_CH*3600-RTA_CM*60")
    add('if %RTA_CH% LSS 10 (set "RTA_SH=0%RTA_CH%") else (set "RTA_SH=%RTA_CH%")')
    add('if %RTA_CM% LSS 10 (set "RTA_SM=0%RTA_CM%") else (set "RTA_SM=%RTA_CM%")')
    add('if %RTA_CS% LSS 10 (set "RTA_SS=0%RTA_CS%") else (set "RTA_SS=%RTA_CS%")')
    add('set "RTA_TXT=%RTA_SH%:%RTA_SM%:%RTA_SS%"')
    add("exit /b")
    add("")
    # ---- 时长（1 小时 23 分）----
    add(":rta_fmt")
    add('set "RTA_TXT=未知"')
    add('if "%1"=="" exit /b')
    add("set /a RTA_F=%1")
    add("if %RTA_F% LSS 0 exit /b")
    add("if %RTA_F% LSS 60 goto :rta_fmt_sec")
    add("set /a RTA_FH=RTA_F/3600")
    add("set /a RTA_FM=(RTA_F-RTA_FH*3600)/60")
    add("set /a RTA_FS=RTA_F-RTA_FH*3600-RTA_FM*60")
    add("if %RTA_FH% GEQ 1 goto :rta_fmt_hour")
    add("if %RTA_FS% GEQ 1 goto :rta_fmt_min")
    add('set "RTA_TXT=%RTA_FM% 分"')
    add("exit /b")
    add(":rta_fmt_hour")
    add("if %RTA_FM% LSS 1 goto :rta_fmt_hour_only")
    add('set "RTA_TXT=%RTA_FH% 小时 %RTA_FM% 分"')
    add("exit /b")
    add(":rta_fmt_hour_only")
    add('set "RTA_TXT=%RTA_FH% 小时"')
    add("exit /b")
    add(":rta_fmt_min")
    add('set "RTA_TXT=%RTA_FM% 分 %RTA_FS% 秒"')
    add("exit /b")
    add(":rta_fmt_sec")
    add('set "RTA_TXT=%RTA_F% 秒"')
    add("exit /b")
    add("")
    # ---- 剩余时间估算 ----
    #
    # 三种情况：
    #  1) 有历史记录、且已经有工程跑完：用「实际/预估」的比例（RTA_SCALE，百分数）
    #     去修正剩余部分 —— 机器快慢、场景轻重都会自动吃进去。
    #     用百分数而不是直接乘，是因为 set /a 只有 32 位：秒数直接相乘很容易溢出。
    #  2) 有历史记录但还没开跑：直接用静态预估。
    #  3) 完全没有历史：用「已跑工程的实测平均」乘剩余个数。
    add(":rta_plan")
    add('set /a RTA_REMAIN=0')
    add("if %RTA_P_FROM% LEQ 0 goto :rta_plan_live")
    add("if %RTA_P_BEFORE% LEQ 0 goto :rta_plan_static")
    add("if %RTA_ELAPSED% LEQ 0 goto :rta_plan_static")
    add("set /a RTA_SCALE=RTA_ELAPSED*100/RTA_P_BEFORE")
    add("if %RTA_SCALE% LSS 25 set /a RTA_SCALE=25")
    add("if %RTA_SCALE% GTR 400 set /a RTA_SCALE=400")
    add("set /a RTA_REMAIN=RTA_P_FROM*RTA_SCALE/100")
    add("exit /b")
    add(":rta_plan_static")
    add("set /a RTA_REMAIN=RTA_P_FROM")
    add("exit /b")
    add(":rta_plan_live")
    add("if %RTA_P_DONE% LEQ 0 exit /b")
    add("if %RTA_ELAPSED% LEQ 0 exit /b")
    add("set /a RTA_REMAIN=RTA_ELAPSED*RTA_P_LEFT/RTA_P_DONE")
    add("exit /b")
    add("")
    add(":rta_show_plan")
    add('if "%RTA_CLOCK_OK%"=="0" exit /b')
    add("call :rta_clock %RTA_ELAPSED%")
    add('set "RTA_LINE=  已用 %RTA_TXT%"')
    add("if %RTA_REMAIN% LEQ 0 goto :rta_show_plan_wait")
    add("call :rta_fmt %RTA_REMAIN%")
    add('set "RTA_LINE=%RTA_LINE% · 预计剩余 %RTA_TXT%"')
    add("set /a RTA_ETA=RTA_NOW+RTA_REMAIN")
    add("if %RTA_ETA% GEQ 86400 set /a RTA_ETA-=86400")
    add("call :rta_tod %RTA_ETA%")
    add('set "RTA_LINE=%RTA_LINE% · 预计 %RTA_HHMM% 完成"')
    add("echo %RTA_LINE%")
    add("exit /b")
    add(":rta_show_plan_wait")
    add('set "RTA_LINE=%RTA_LINE% · 剩余时间待估算"')
    add("echo %RTA_LINE%")
    add("exit /b")
    add("")
    add(":rta_show_used")
    add('if "%RTA_CLOCK_OK%"=="0" exit /b')
    add("call :rta_clock %RTA_ELAPSED%")
    add("echo   已用 %RTA_TXT% · 这是最后一个工程")
    add("exit /b")
    add("")
    add(":rta_stamp_item")
    add("call :rta_clock %RTA_SPENT%")
    add('set "RTA_SPENT_TXT=%RTA_TXT%"')
    add("call :rta_delta %RTA_START% %RTA_NOW%")
    add("call :rta_clock %RTA_DT%")
    add('set "RTA_USED_TXT=%RTA_TXT%"')
    add("exit /b")
    add("")
    # ---- 关机倒计时 ----
    #
    # 仍然不在前面就先 shutdown /s /t 60：那样一来 Windows 会弹出自己的倒计时提示框
    # 抢走焦点，用户按的「任意键」落在系统弹窗上、命令窗口收不到，反而取消不了。
    # 倒计时留在本窗口里数，焦点一直在命令行，按任意键才一定能取消；
    # 关掉窗口（结束进程）同样取消。
    #
    # 但「怎么数」交给了 render_shutdown.ps1，BAT 只负责「数到 0 就关机」：
    # v1.7.6 是自己逐秒 `timeout /t 1`、再用 `if errorlevel 1` 判断「用户按了键」。
    # 实测（Windows 11 22631）timeout 被按键打断后**仍然返回 0**，这个判断永远不成立，
    # 于是出现「按任意键倒计时照旧走完、最后照样关机，只有关窗口才取消」——用户报的
    # 就是这一条。PowerShell 那边直接读控制台输入记录，按键一定能被认出来。
    #
    # 退出码：0 = 数到 0；10 = 按键取消；20 = 读不到键盘；30 = 检测异常。
    #
    # 这里按「完全相等」判断，而不是 if errorlevel N：后者是「大于等于」，脚本根本
    # 没跑起来（被组策略拦住、PowerShell 被裁掉）时返回的 1 会落进某个分支里，
    # 打印出「已取消关机」这种与事实不符的话。精确比对之后，凡是 0/10/20/30 以外
    # 的值 —— 包括 1、9009、0xC000013A —— 一律走「执行失败」，同样不关机。
    add(":rta_shutdown_run")
    add("echo.")
    add("echo ------------------------------------------------------------")
    add("echo   渲染已全部完成，正在准备关机倒计时 ...")
    add('if not exist "%RTA_SHD%" goto :rta_shutdown_noscript')
    add('"%RTA_PS%" -NoProfile -NonInteractive -ExecutionPolicy Bypass '
        '-File "%RTA_SHD%" -Seconds %RTA_DELAY%')
    add('if "%errorlevel%"=="0" goto :rta_shutdown_fire')
    add('if "%errorlevel%"=="10" goto :rta_shutdown_cancel')
    add('if "%errorlevel%"=="20" goto :rta_shutdown_nokey')
    add("goto :rta_shutdown_broken")
    add(":rta_shutdown_noscript")
    add("echo   [!] 缺少倒计时脚本 %s，无法判断按键，已跳过自动关机。" % SHUTDOWN_FILENAME)
    add("echo       请确认渲染结果后手动关机（重新点一次「开始渲染」会重新写出该脚本）。")
    add("goto :rta_shutdown_hold")
    add(":rta_shutdown_nokey")
    add("echo   [!] 本窗口读不到键盘，无法判断按键，已跳过自动关机。")
    add("echo       请确认渲染结果后手动关机。")
    add("goto :rta_shutdown_hold")
    add(":rta_shutdown_broken")
    add("echo   [!] 倒计时脚本执行失败（PowerShell 不可用或被杀软拦住），已跳过自动关机。")
    add("echo       请确认渲染结果后手动关机。")
    add("goto :rta_shutdown_hold")
    add(":rta_shutdown_cancel")
    add("echo.")
    add("echo   [ok] 已取消关机，电脑继续运行（渲染结果都已保存）")
    add(":rta_shutdown_hold")
    add("echo   按任意键关闭本窗口。")
    add("pause >nul")
    add("exit /b")
    add(":rta_shutdown_fire")
    add("echo.")
    add("echo   正在关机 ...")
    add('"%RTA_EXE_SHUTDOWN%" /s /f /t 0 >nul 2>nul')
    add("if errorlevel 1 goto :rta_shutdown_denied")
    add("exit /b")
    add(":rta_shutdown_denied")
    add("echo   [!] 关机命令执行失败（可能没有权限），请手动关机。")
    add("echo   按任意键关闭本窗口。")
    add("pause >nul")
    add("exit /b")
    add("")

    return "\r\n".join(lines) + "\r\n"


def watch_script_path(queue_dir):
    if not queue_dir:
        return ""
    return os.path.join(queue_dir, WATCH_FILENAME)


def write_watch_script(queue_dir, force=False):
    """把逐帧监视器写到队列目录。返回 (路径, 错误说明)。

    脚本很短且不依赖队列内容，只有内容变了才重写，免得每次点渲染都动磁盘。
    """
    path = watch_script_path(queue_dir)
    if not path:
        return "", "尚未指定渲染队列目录"
    data = WATCH_SCRIPT.encode("utf-8")
    if not force:
        try:
            with open(path, "rb") as fp:
                if fp.read() == data:
                    return path, ""
        except Exception:
            pass
    try:
        tmp = path + ".tmp"
        with open(tmp, "wb") as fp:
            fp.write(data)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
        with open(path, "rb") as fp:
            if fp.read() != data:
                return "", "监视器脚本写入后校验不一致：%s" % path
    except Exception as exc:
        return "", "写入监视器脚本失败：%s" % exc
    return path, ""


def shutdown_script_path(queue_dir):
    if not queue_dir:
        return ""
    return os.path.join(queue_dir, SHUTDOWN_FILENAME)


def write_shutdown_script(queue_dir, force=False):
    """把关机倒计时脚本写到队列目录。返回 (路径, 错误说明)。

    编码必须是「UTF-8 带 BOM + CRLF」：Windows PowerShell 5.1 读没有 BOM 的 .ps1
    会按当前 ANSI 代码页解，中文全成乱码（实测直接 ParserError，整份脚本跑不起来），
    而 .ps1 里只写 LF 也不稳妥 —— 这里按 Windows 原生的写法落盘。
    """
    path = shutdown_script_path(queue_dir)
    if not path:
        return "", "尚未指定渲染队列目录"
    data = SHUTDOWN_SCRIPT.replace("\r\n", "\n").replace("\n", "\r\n")
    data = data.encode("utf-8-sig")
    if not force:
        try:
            with open(path, "rb") as fp:
                if fp.read() == data:
                    return path, ""
        except Exception:
            pass
    try:
        tmp = path + ".tmp"
        with open(tmp, "wb") as fp:
            fp.write(data)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
        with open(path, "rb") as fp:
            if fp.read() != data:
                return "", "倒计时脚本写入后校验不一致：%s" % path
    except Exception as exc:
        return "", "写入倒计时脚本失败：%s" % exc
    return path, ""


def write_queue_bat(queue_dir, shutdown_after, names=None, compact=False):
    """写出 BAT，并让耗时记录的编码与脚本代码页保持一致。

    返回值：(脚本路径, 错误说明, 脚本编码)。编码用于同步耗时记录，
    调用方不用时可以忽略。
    """
    if not queue_dir:
        return "", "尚未指定渲染队列目录", ""
    path = queue_bat_path(queue_dir)
    names = [n for n in (names or []) if n]
    exe = blender_executable()
    est = estimate_render_seconds(names, read_render_times(queue_dir))
    # 监视器写不出来（目录只读、被杀软锁住）就退回内联表达式：逐帧概况没有，
    # 但渲染本身不能因此停摆。
    _watch, watch_err = write_watch_script(queue_dir)
    use_watch = not watch_err
    # 倒计时脚本写不出来时 BAT 仍然照写：它自己会带一句「缺少倒计时脚本，已跳过
    # 自动关机」，比整个「开始渲染」失败要好 —— 渲染本身不受影响。
    _shd, shd_err = write_shutdown_script(queue_dir)
    if shd_err:
        print("[渲染助手] %s（本次渲染完成后不会自动关机）" % shd_err)
    text = _bat_text(exe, bool(shutdown_after), names, estimates=est,
                     compact=compact, use_watch=use_watch)
    codec = "gbk"
    try:
        data = text.encode("gbk")
    except UnicodeEncodeError:
        # 有 GBK 表示不了的文件名（emoji 等）。首选 8.3 短名：整份脚本保持
        # ASCII/GBK，不需要在文件中途切代码页，cmd 就不会错位续读。
        resolved, labels, ok = [], [], True
        for name in names:
            try:
                name.encode("gbk")
                resolved.append(name)
                labels.append(name)
                continue
            except UnicodeEncodeError:
                short = _short_ascii_path(os.path.join(queue_dir, name))
                if not short:
                    ok = False
                    break
                resolved.append(short)
                labels.append("")  # 短名对用户无意义，注释只留序号
        if ok:
            try:
                exe.encode("gbk")
            except UnicodeEncodeError:
                exe_ascii = _short_ascii_path(exe)
                if exe_ascii:
                    exe = exe_ascii
                else:
                    ok = False
            if ok:
                try:
                    # 用短名时不再记录耗时：名字已经对不上，记下去只会污染历史
                    text = _bat_text(exe, bool(shutdown_after), resolved,
                                     labels=labels, estimates=est, use_stats=False,
                                     compact=compact, use_watch=use_watch)
                    data = text.encode("gbk")
                except UnicodeEncodeError:
                    ok = False
        if not ok:
            # 短名不可用（8.3 被关闭）或程序路径本身无法转写：退回 UTF-8。
            # 脚本头部会先 chcp 65001 再 goto 回文件头重跑一次，保证解析器
            # 从一开始就用新代码页，不会出现错位续读导致的误报行。
            text = _bat_text(exe, bool(shutdown_after), names,
                             codepage=65001, estimates=est,
                             compact=compact, use_watch=use_watch)
            data = text.encode("utf-8")
            codec = "utf-8"
    try:
        with open(path, "wb") as fp:
            fp.write(data)
        # 落盘后回读校验：杀软/占用导致的截断在这里就能发现，而不是等渲染失败
        with open(path, "rb") as fp:
            if fp.read() != data:
                return "", "脚本写入后校验不一致：%s" % path, ""
    except Exception as exc:
        return "", "写入脚本失败：%s" % exc, ""
    sync_render_times(queue_dir, codec)
    return path, "", codec


def save_blend_copy(target, relative_remap):
    filepaths = None
    saved_version = None
    compress = False
    try:
        filepaths = bpy.context.preferences.filepaths
        saved_version = filepaths.save_version
        compress = bool(filepaths.use_file_compression)
    except Exception:
        filepaths = None
        saved_version = None
        compress = False
    try:
        if filepaths is not None:
            filepaths.save_version = 0
        return bpy.ops.wm.save_as_mainfile(
            filepath=target,
            check_existing=False,
            copy=True,
            compress=compress,
            relative_remap=relative_remap,
        )
    finally:
        if filepaths is not None and saved_version is not None:
            try:
                filepaths.save_version = saved_version
            except Exception:
                pass


def _on_shutdown_toggle(self, context):
    try:
        queue_dir = get_queue_dir()
        path = queue_bat_path(queue_dir)
        # 只改写本插件生成的脚本，避免把用户自己的同名脚本覆盖掉
        if not path or not os.path.isfile(path) or not is_own_bat(path):
            return
        write_queue_bat(queue_dir, self.shutdown_after,
                        ordered_queue_names(queue_dir),
                        compact=bool(getattr(self, "compact_bat", False)))
    except Exception:
        pass


# --------------------------------------------------------------------------
# 开始渲染后退出 Blender
#
# 时机很关键：命令行窗口由 os.startfile 交给系统另起一个独立进程，Blender 退出
# 不会连带杀掉它；但脚本刚启动的头几百毫秒还在读盘，这时候退出虽然不影响它，
# 用户却会看到「什么都没弹出来 Blender 就没了」。所以延迟 QUIT_DELAY 秒再退。
# --------------------------------------------------------------------------

_quit_state = {"armed": False}


def _quit_blender_timer():
    """定时器回调：真正退出 Blender。按「命令 → 关窗」的顺序尝试。"""
    _quit_state["armed"] = False
    try:
        bpy.ops.wm.quit_blender()
        return None
    except Exception as exc:
        print("[渲染助手] 自动退出 Blender 失败（quit_blender）：%s" % exc)
    try:
        bpy.ops.wm.window_close()
        return None
    except Exception as exc:
        print("[渲染助手] 自动退出 Blender 失败（window_close）：%s" % exc)
    # 两种方式都失败就保持打开：宁可没退成，也不要粗暴地杀掉进程
    return None


def arm_quit_timer():
    """安排一次延迟退出。重复调用只生效一次。"""
    if _quit_state["armed"]:
        return True
    _quit_state["armed"] = True
    try:
        bpy.app.timers.register(_quit_blender_timer, first_interval=QUIT_DELAY)
    except Exception as exc:
        _quit_state["armed"] = False
        print("[渲染助手] 无法安排退出 Blender：%s" % exc)
        return False
    return True


def save_current_blend():
    """退出前保存当前工程。返回 (能否退出, 说明)。

    只在「有未保存修改 + 工程有路径」时才写盘：没有修改就不该平白写一次
    （还会顺带生成一堆 .blend1 备份）。
    """
    try:
        dirty = bool(bpy.data.is_dirty)
    except Exception:
        dirty = False
    if not dirty:
        return True, ""
    try:
        if not bpy.data.is_saved:
            return False, "当前工程从未保存过，没有可写入的路径"
    except Exception:
        pass
    try:
        bpy.ops.wm.save_mainfile()
        return True, ""
    except Exception as exc:
        return False, str(exc)


# 偏好里的路径是逐字输入触发的：每敲一个字符就同步写一次盘，实测输入
# 「C:\Users\15636\Desktop\渲染队列」会写 26 次。改为 0.4 秒防抖：停止输入
# 后才落盘一次；定时器跑不起来的环境（后台/无事件循环）退回立即写入。
DEBOUNCE_SECONDS = 0.4
_debounce = {"pending": False}


def _flush_queue_dir_pref():
    """定时器回调：把当前偏好里的目录路径写进配置文件，然后自行注销。"""
    _debounce["pending"] = False
    p = get_prefs()
    if p is None:
        return None
    try:
        value = p.queue_dir
    except Exception:
        return None
    err = persist_queue_dir(value)
    if err and not _config_state["warned"]:
        _config_state["warned"] = True
        print("[渲染助手] 队列目录写入配置文件失败：%s" % err)
    return None


def flush_queue_dir_pref():
    """立即落盘待写路径（定时器还没跑到时由操作符主动调用）。"""
    if not _debounce["pending"]:
        return
    try:
        if bpy.app.timers.is_registered(_flush_queue_dir_pref):
            bpy.app.timers.unregister(_flush_queue_dir_pref)
    except Exception:
        pass
    _flush_queue_dir_pref()


def _schedule_queue_dir_flush():
    try:
        if bpy.app.timers.is_registered(_flush_queue_dir_pref):
            bpy.app.timers.unregister(_flush_queue_dir_pref)
        bpy.app.timers.register(_flush_queue_dir_pref, first_interval=DEBOUNCE_SECONDS)
    except Exception:
        return False
    _debounce["pending"] = True
    return True


def _on_queue_dir_pref_update(self, context):
    if _schedule_queue_dir_flush():
        return
    # 后台模式等没有事件循环的环境：定时器注册不上，只能同步写
    err = persist_queue_dir(self.queue_dir)
    if err and not _config_state["warned"]:
        _config_state["warned"] = True
        print("[渲染助手] 队列目录写入配置文件失败：%s" % err)


class RTA_AddonPreferences(AddonPreferences):
    bl_idname = _ADDON_ID or "rta_preferences"

    queue_dir: StringProperty(
        name="渲染队列目录",
        subtype='DIR_PATH',
        default="",
        description="加入渲染队列的 .blend 副本存放位置；留空则回退为「工程目录/RenderQueue」",
        update=_on_queue_dir_pref_update)

    def draw(self, context):
        layout = self.layout
        layout.use_property_decorate = False

        col = layout.column()
        col.prop(self, "queue_dir")

        row = col.row(align=True)
        row.scale_y = 0.8
        row.active = False
        row.label(text="留空则使用「工程目录 / RenderQueue」", icon='INFO')

        row = col.row(align=True)
        row.scale_y = 0.78
        if _config_state["error"]:
            row.label(text="配置文件读写失败：%s" % shorten_path(_config_state["error"], 36),
                      icon='ERROR')
        else:
            paths = _config_paths()
            where = _config_state["path"] or (paths[0] if paths else "")
            row.active = False
            if where:
                text = shorten_path(where, 34)
                stamp = _config_state["updated"]
                if stamp:
                    text = "%s · %s" % (text, stamp[-8:])
                row.label(text=text, icon='FILE_CACHE')
            else:
                row.label(text="配置文件不可用（临时运行模式）", icon='ERROR')

        layout.separator()

        row = layout.row(align=True)
        row.alignment = 'RIGHT'
        row.scale_y = 0.8
        row.label(text="开发：%s" % DEV_NAME, icon='USER')
        row.label(text="v%s" % ".".join(str(v) for v in bl_info["version"]))


class RTA_Properties(PropertyGroup):
    queue_dir: StringProperty(
        name="队列目录", subtype='DIR_PATH', default="",
        description="队列目录（仅在插件偏好设置不可用时使用，例如从文本编辑器直接运行）")
    blend_filename: StringProperty(
        name="队列文件名", default="",
        description="加入队列时使用的文件名；留空则用当前工程的文件名；工程未保存且留空则为 untitled")
    last_saved_path: StringProperty(name="最近加入", default="")
    last_saved_time: StringProperty(name="加入时间", default="")
    queue_current: StringProperty(
        name="队列当前工程", default="",
        description="渲染队列中代表当前工程的 .blend 文件名，「删除其它工程」时会保留它")
    show_all: BoolProperty(
        name="显示全部", default=False,
        description="队列超过 %d 项时是否展开显示全部；展开后可以调整每一项的渲染顺序" % QUEUE_LIST_LIMIT)

    shutdown_after: BoolProperty(
        name="完成后关机", default=False,
        description="勾选后，渲染结束会开始 60 秒关机倒计时；倒计时中在命令行里按任意键即取消",
        update=_on_shutdown_toggle)

    quit_after_start: BoolProperty(
        name="开始渲染后退出 Blender", default=False,
        description="勾选后，点「开始渲染」会在命令行窗口弹出后自动退出当前 Blender"
                    "（渲染在命令行里继续跑，不再占用内存与显卡；未保存的修改请勾选弹窗里的保存选项）")

    compact_bat: BoolProperty(
        name="简洁显示", default=True,
        description="开启：命令行显示一块概况面板（队列清单、总进度条、当前帧耗时、"
                    "剩余时间与预计完成时刻），隐藏 Blender 的逐帧刷屏，完整输出仍写入 "
                    + RAW_FILENAME + " 备查\n"
                    "关闭：详细模式，显示 Blender 的原始逐帧输出",
        update=_on_shutdown_toggle)


class RTA_OT_set_queue_dir(Operator):
    bl_idname = "rta.set_queue_dir"
    bl_label = "指定渲染队列目录"
    bl_description = ("弹窗选择一个文件夹，用于存放加入渲染队列的 .blend 副本"
                      "（清空该目录设置即回退为「工程目录/RenderQueue」）")

    directory: StringProperty(subtype='DIR_PATH')

    def invoke(self, context, event):
        current = get_queue_dir()
        if current and os.path.isdir(current):
            self.directory = current
        if bpy.app.background:
            return self.execute(context)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        raw = (self.directory or "").strip()
        if not raw:
            self.report({'WARNING'}, "未选择队列目录")
            return {'CANCELLED'}
        target = normalize_dir(raw)
        reason = unsafe_queue_dir_reason(target)
        if reason:
            self.report({'ERROR'}, "不能用作队列目录：%s（请选择专门存放队列副本的文件夹）" % reason)
            return {'CANCELLED'}
        try:
            os.makedirs(target, exist_ok=True)
        except Exception as exc:
            self.report({'ERROR'}, "无法创建队列目录：%s" % exc)
            return {'CANCELLED'}
        if not os.path.isdir(target):
            self.report({'ERROR'}, "队列目录不可用：%s" % target)
            return {'CANCELLED'}
        if not set_queue_dir_setting(target):
            self.report({'ERROR'}, "无法写入该设置（插件偏好设置不可用）")
            return {'CANCELLED'}

        err = persist_queue_dir(target)
        if not err:
            self.report({'INFO'}, "渲染队列目录已设为：%s（已写入配置文件）" % target)
            return {'FINISHED'}
        self.report({'WARNING'}, "队列目录已设为：%s；但写入配置文件失败，重启后可能无法自动恢复：%s"
                    % (target, err))
        return {'FINISHED'}


class RTA_OT_add_to_queue(Operator):
    bl_idname = "rta.add_to_queue"
    bl_label = "添加当前工程到渲染队列"
    bl_description = ("把当前 .blend 复制到「指定的队列目录」"
                      "（固定用工程名，同名直接覆盖；当前正在编辑的文件不受影响；"
                      "工程未保存时直接从内存写出副本）")

    def execute(self, context):
        scene = context.scene
        s = scene.rta
        flush_queue_dir_pref()

        # 先把「注定失败」的工程拦在队列外：0 像素分辨率的副本进了队列，
        # 唯一的后果就是渲染时整段报错、什么都不产出，事后很难看出原因。
        problem = blocking_render_problem(scene)
        if problem:
            self.report({'ERROR'}, "当前工程无法后台渲染：%s" % problem)
            return {'CANCELLED'}

        queue_dir, err = ensure_queue_dir(get_queue_dir())
        if not queue_dir:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}

        # 偏好里可以直接手输路径，绕开「指定队列目录」操作符的安全检查，
        # 这里补一道，避免把副本写进系统目录或工程目录。
        reason = unsafe_queue_dir_reason(queue_dir)
        if reason:
            self.report({'ERROR'}, "不能把队列副本写入该目录：%s（请改选专门存放副本的文件夹）" % reason)
            return {'CANCELLED'}

        source = current_blend_path()
        name = (s.blend_filename or "").strip()
        custom_name = bool(name)
        if not name and source:
            name = os.path.basename(source)
        if not name:
            name = "untitled.blend"
        name = bpy.path.clean_name(os.path.splitext(name)[0]) or "untitled"
        filename = "%s.blend" % name
        target = os.path.join(queue_dir, filename)

        if source and os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(target)):
            self.report({'WARNING'}, "队列目录就是工程所在目录且同名，副本会覆盖原工程，已取消（请改目录或改文件名）")
            return {'CANCELLED'}

        overwrote = os.path.isfile(target)
        order_before = ordered_queue_names(queue_dir)
        try:
            result = save_blend_copy(target, bool(source))
        except Exception as exc:
            self.report({'ERROR'}, "加入队列失败：%s" % exc)
            return {'CANCELLED'}
        if 'FINISHED' not in result:
            self.report({'ERROR'}, "加入队列被取消")
            return {'CANCELLED'}

        remove_blend_backups(queue_dir, filename)
        _invalidate_scan_cache()

        if filename not in order_before:
            order_before.append(filename)
        save_queue_order(queue_dir, order_before)
        add_managed_name(queue_dir, filename)

        s.queue_current = filename
        s.last_saved_path = target
        s.last_saved_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 名称框只对这一次生效：留着旧名字，下一个工程会直接覆盖刚加进来的副本
        s.blend_filename = ""

        named = "（自定义名：%s）" % filename if custom_name else ""
        # 相机这类问题不拦，但必须让用户在加入队列的这一刻就知道，
        # 免得等到渲染窗口一闪而过才发现什么都没出来。
        warning = scene_render_warning(scene)
        tail = "；注意：%s" % warning if warning else ""
        if not source:
            self.report({'INFO'}, "工程尚未保存，已从内存状态写出队列副本%s：%s%s"
                        % (named, target, tail))
        elif overwrote:
            self.report({'INFO'}, "已覆盖队列副本%s：%s%s" % (named, target, tail))
        else:
            self.report({'INFO'}, "已加入渲染队列%s：%s%s" % (named, target, tail))
        return {'FINISHED'}


class RTA_OT_move_queue_file(Operator):
    bl_idname = "rta.move_queue_file"
    bl_label = "调整渲染顺序"
    bl_description = "上移/下移该工程，改变批量渲染时的执行先后（改完立即生效，无需重排其它项）"
    bl_options = {'INTERNAL'}

    filename: StringProperty(default="", options={'SKIP_SAVE'})
    direction: StringProperty(default="UP", options={'SKIP_SAVE'})

    def execute(self, context):
        queue_dir = get_queue_dir()
        if not queue_dir or not os.path.isdir(queue_dir):
            self.report({'ERROR'}, "队列目录不可用，请先指定队列目录")
            return {'CANCELLED'}

        names = ordered_queue_names(queue_dir)
        if self.filename not in names:
            self.report({'WARNING'}, "队列里没有这个工程：%s" % (self.filename or "?"))
            return {'CANCELLED'}

        index = names.index(self.filename)
        step = -1 if str(self.direction).upper() == "UP" else 1
        target = index + step
        if target < 0 or target >= len(names):
            return {'CANCELLED'}

        names[index], names[target] = names[target], names[index]
        if not save_queue_order(queue_dir, names):
            self.report({'ERROR'}, "顺序写入失败，请检查队列目录是否可写")
            return {'CANCELLED'}
        return {'FINISHED'}


class RTA_OT_sort_queue_by_name(Operator):
    bl_idname = "rta.sort_queue_by_name"
    bl_label = "按名称重排渲染顺序"
    bl_description = "把整个队列恢复为按文件名升序（渲染仍严格按面板显示的顺序执行）"

    def execute(self, context):
        queue_dir = get_queue_dir()
        if not queue_dir or not os.path.isdir(queue_dir):
            self.report({'ERROR'}, "队列目录不可用，请先指定队列目录")
            return {'CANCELLED'}

        names = [item[1] for item in scan_blend_files(queue_dir)]
        if not names:
            self.report({'WARNING'}, "队列为空，无可排序内容")
            return {'CANCELLED'}

        names.sort(key=lambda name: name.lower())
        if not save_queue_order(queue_dir, names):
            self.report({'ERROR'}, "顺序写入失败，请检查队列目录是否可写")
            return {'CANCELLED'}
        self.report({'INFO'}, "已按名称重排 %d 个工程" % len(names))
        return {'FINISHED'}


class RTA_OT_delete_queue_file(Operator):
    bl_idname = "rta.delete_queue_file"
    bl_label = "从渲染队列中删除该工程"
    bl_description = "删除队列目录下的这个 .blend 工程文件（会先弹窗确认）"

    filename: StringProperty(default="")

    def invoke(self, context, event):
        if not self.filename:
            self.report({'ERROR'}, "未指定要删除的文件")
            return {'CANCELLED'}
        if bpy.app.background:
            return self.execute(context)
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        s = context.scene.rta
        queue_dir = get_queue_dir()
        target, err = guard_blend_target(queue_dir, self.filename)
        if err:
            self.report({'WARNING'}, "未删除：%s" % err)
            return {'CANCELLED'}
        try:
            os.remove(target)
        except Exception as exc:
            self.report({'ERROR'}, "删除失败：%s" % exc)
            return {'CANCELLED'}
        remove_blend_backups(queue_dir, self.filename)
        remove_managed_name(queue_dir, self.filename)
        _invalidate_scan_cache()
        if os.path.isfile(queue_order_path(queue_dir)):
            save_queue_order(queue_dir,
                             [n for n in load_queue_order(queue_dir) if n != self.filename])
        if s.queue_current == self.filename:
            s.queue_current = ""
        if s.last_saved_path and os.path.basename(s.last_saved_path) == self.filename:
            s.last_saved_path = ""
        self.report({'INFO'}, "已删除：%s" % self.filename)
        return {'FINISHED'}


class RTA_OT_delete_other_blends(Operator):
    bl_idname = "rta.delete_other_blends"
    bl_label = "删除渲染队列中的其它工程"
    bl_description = ("删除队列目录下除「当前工程」以外的所有 .blend 文件"
                      "（会先弹窗确认；正在编辑的文件永远不会被删除）")

    def invoke(self, context, event):
        if bpy.app.background:
            return self.execute(context)
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        scene = context.scene
        queue_dir = get_queue_dir()
        if not queue_dir or not os.path.isdir(queue_dir):
            self.report({'ERROR'}, "队列目录不可用，请先保存工程并加入队列")
            return {'CANCELLED'}

        reason = unsafe_queue_dir_reason(queue_dir)
        if reason:
            self.report({'ERROR'}, "已阻止批量删除：%s" % reason)
            return {'CANCELLED'}

        keep = queue_current_entry(scene)
        if not keep:
            self.report({'ERROR'}, "队列里没识别到当前工程，请先点「添加当前工程」再删除其它")
            return {'CANCELLED'}

        deleted, skipped, unmanaged = [], [], []
        managed = managed_blend_names(queue_dir)
        for name, _size in list_blend_files(queue_dir, limit=1000):
            if name == keep:
                continue
            if name not in managed:
                # 没经「加入队列」登记过 → 很可能是用户自己的原工程，不动
                unmanaged.append(name)
                continue
            target, err = guard_blend_target(queue_dir, name)
            if err:
                skipped.append(name)
                continue
            try:
                os.remove(target)
                deleted.append(name)
                remove_blend_backups(queue_dir, name)
                remove_managed_name(queue_dir, name)
            except Exception:
                skipped.append(name)

        if deleted:
            save_queue_order(queue_dir, [keep])
            _invalidate_scan_cache()
            note = ""
            if skipped:
                note += "；跳过 %d 个" % len(skipped)
            if unmanaged:
                note += "；保留 %d 个未加入队列的 .blend（不做删除）" % len(unmanaged)
            self.report({'INFO'}, "已删除 %d 个工程，保留：%s%s" % (
                len(deleted), keep, note))
            return {'FINISHED'}
        if unmanaged:
            self.report({'WARNING'}, "没有可删除的队列工程；%d 个 .blend 未加入过队列，已保留（保留：%s）"
                        % (len(unmanaged), keep))
            return {'CANCELLED'}
        self.report({'WARNING'}, "没有可删除的工程（保留：%s）" % keep)
        return {'CANCELLED'}


class RTA_OT_start_render(Operator):
    bl_idname = "rta.start_render"
    bl_label = "开始渲染"
    bl_description = ("先清理本插件以前生成的渲染脚本，再重新生成 render_queue.bat 并立即执行"
                      "（等同双击运行，会弹出命令行窗口逐个渲染，窗口里显示总进度与耗时预估）；"
                      "勾选「完成后自动关机」时渲染结束后倒计时关机，"
                      "勾选「开始渲染后退出 Blender」时会自动退出当前 Blender")

    save_before_quit: BoolProperty(
        name="退出前先保存当前工程",
        default=True,
        description="勾选后，在退出 Blender 之前先保存当前工程，避免未保存的修改丢失",
        options={'SKIP_SAVE'})

    def invoke(self, context, event):
        # 勾了「完成后自动关机」或「开始渲染后退出 Blender」时先确认：
        # 这两件事一旦发生都不好挽回（关机不可逆、退出会带走未保存的修改）。
        # 后台模式没有交互界面，直接执行（脚本调用语义保持不变）。
        s = context.scene.rta
        if bpy.app.background or not (s.shutdown_after or s.quit_after_start):
            return self.execute(context)
        try:
            return context.window_manager.invoke_props_dialog(
                self, width=430, confirm_text="开始渲染", text="确认开始渲染")
        except Exception:
            # 个别版本的 invoke_props_dialog 不吃 confirm_text / text
            return context.window_manager.invoke_props_dialog(self, width=430)

    def draw(self, context):
        # 仅确认弹窗会用到；execute 路径不会调用 draw。
        layout = self.layout
        s = context.scene.rta
        col = layout.column(align=True)
        if s.shutdown_after:
            col.label(text="渲染完成后将自动关机（60 秒倒计时，按任意键可取消）",
                      icon='ERROR')
        if s.quit_after_start:
            col.label(text="点确定后会退出 Blender，渲染在命令行窗口里继续",
                      icon='ERROR')
            try:
                dirty = bool(bpy.data.is_dirty)
                saved = bool(bpy.data.is_saved)
            except Exception:
                dirty = False
                saved = True
            if dirty and saved:
                col.prop(self, "save_before_quit")
            elif dirty:
                box = col.box()
                box.label(text="当前工程还没保存过，退出后会丢失内容", icon='ERROR')
                box.label(text="建议先按 Ctrl+Shift+S 另存，再回来渲染")

        queue_dir = get_queue_dir()
        names = ordered_queue_names(queue_dir)
        col.separator()
        col.label(text="本次队列：%d 个工程" % len(names), icon='FILE_BLEND')
        total, has_history = queue_time_estimate(queue_dir, names)
        if has_history:
            col.label(text="预计耗时：约 %s（依据以往记录）" % format_seconds(total),
                      icon='TIME')
        else:
            col.label(text="预计耗时：首次渲染，暂无记录", icon='TIME')
        col.label(text=shorten_path(queue_dir, 48) if queue_dir else "尚未指定队列目录",
                  icon='FILE_FOLDER')

    def execute(self, context):
        s = context.scene.rta
        flush_queue_dir_pref()

        queue_dir, err = ensure_queue_dir(get_queue_dir())
        if not queue_dir:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}

        removed, busy = purge_bat_files(queue_dir)

        names = ordered_queue_names(queue_dir)
        if not names:
            # 先判断再写脚本：旧实现会先落一份「遍历 *.blend」的脚本再取消，
            # 目录里白留一个能被误当成有效队列的 render_queue.bat。
            self.report({'WARNING'}, "%s队列目录里没有 .blend 工程，已取消" % purge_note(removed, busy))
            return {'CANCELLED'}

        occupied = queue_bat_path(queue_dir)
        if occupied and os.path.isfile(occupied) and not is_own_bat(occupied):
            # 同名脚本不是本插件生成的（没有标记），不覆盖、不删除，交给用户处理
            self.report({'ERROR'}, "队列目录里的 render_queue.bat 不是本插件生成的，"
                                   "为避免覆盖已取消；请把它改名或移走后再试")
            return {'CANCELLED'}

        bat, err, _codec = write_queue_bat(queue_dir, s.shutdown_after, names,
                                           compact=bool(getattr(s, "compact_bat", False)))
        if not bat:
            existing = queue_bat_path(queue_dir)
            if existing and os.path.isfile(existing):
                bat = existing
                self.report({'WARNING'}, "脚本重写失败（可能上次渲染仍在运行），将直接执行现有脚本")
            else:
                self.report({'ERROR'}, "%s%s" % (
                    err,
                    ("；%d 个旧脚本无法删除（可能正在运行）：%s" % (len(busy), "、".join(busy))) if busy else ""))
                return {'CANCELLED'}

        count = len(names)

        try:
            os.startfile(bat)
        except Exception:
            try:
                import subprocess
                subprocess.Popen(
                    ["cmd.exe", "/c", bat],
                    cwd=queue_dir,
                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010),
                )
            except Exception as exc:
                self.report({'ERROR'}, "启动失败：%s" % exc)
                return {'CANCELLED'}

        prefix = purge_note(removed, busy)
        # 提示日志位置：一旦窗口因为失败停在 pause 上，或人在关机前离开，
        # 这份记录就是唯一能回溯「哪个工程挂了」的依据。
        log_tip = "；状态记录：%s" % os.path.join(queue_dir, LOG_FILENAME)

        quit_requested = bool(s.quit_after_start) and not bpy.app.background
        if quit_requested:
            # 先保存再退出：quit_blender 不会替用户保存，未落盘的内容会直接丢掉。
            if self.save_before_quit:
                ok, why = save_current_blend()
                if not ok:
                    # 保存失败就别退出了 —— 渲染已经跑起来，退出反而会丢数据
                    self.report({'WARNING'}, "渲染已启动（%d 个工程），但保存当前工程失败，"
                                             "已保留 Blender 不退出：%s%s" % (count, why, log_tip))
                    return {'FINISHED'}
            if not arm_quit_timer():
                self.report({'WARNING'}, "渲染已启动（%d 个工程），但无法自动退出 Blender%s"
                            % (count, log_tip))
                return {'FINISHED'}
            shutdown_tip = "，完成后将关机" if s.shutdown_after else ""
            self.report({'INFO'}, "%s已启动渲染（%d 个工程%s），即将退出 Blender%s"
                        % (prefix, count, shutdown_tip, log_tip))
            return {'FINISHED'}

        if s.shutdown_after:
            self.report({'INFO'}, "%s已生成并启动渲染（%d 个工程），完成后将关机%s"
                        % (prefix, count, log_tip))
        else:
            self.report({'INFO'}, "%s已生成并启动渲染（%d 个工程）%s" % (prefix, count, log_tip))
        return {'FINISHED'}


class RTA_OT_reset_queue(Operator):
    bl_idname = "rta.reset_queue"
    bl_label = "重置"
    bl_description = "清空队列和脚本"

    def invoke(self, context, event):
        if bpy.app.background:
            return self.execute(context)
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        queue_dir = get_queue_dir()
        if not queue_dir or not os.path.isdir(queue_dir):
            self.report({'ERROR'}, "队列目录不可用，请先指定队列目录")
            return {'CANCELLED'}

        reason = unsafe_queue_dir_reason(queue_dir)
        if reason:
            self.report({'ERROR'}, "已阻止重置操作：%s" % reason)
            return {'CANCELLED'}

        removed_blend, skipped = 0, 0
        kept_unmanaged = []
        managed = managed_blend_names(queue_dir)
        for name in ordered_queue_names(queue_dir):
            if name not in managed:
                # 未登记的 .blend 不动：队列目录被误设为「装着原工程的文件夹」时，
                # 旧实现会把用户的原工程一起删掉（实机复现）。
                kept_unmanaged.append(name)
                continue
            target, err = guard_blend_target(queue_dir, name)
            if err:
                skipped += 1
                continue
            try:
                os.remove(target)
                removed_blend += 1
            except Exception:
                skipped += 1

        removed_backup = 0
        for name in list_blend_backups(queue_dir):
            try:
                os.remove(os.path.join(queue_dir, name))
                removed_backup += 1
            except Exception:
                pass

        removed_bat, busy_bat = purge_bat_files(queue_dir)
        _invalidate_scan_cache()

        removed_order = 0
        order_path = queue_order_path(queue_dir)
        if order_path and os.path.isfile(order_path):
            try:
                os.remove(order_path)
                removed_order = 1
                _invalidate_order_cache()
            except Exception:
                pass

        # 状态哨兵与状态日志同属本插件的运行痕迹，重置时一并清理；
        # 哨兵文件留着会让下一次渲染误判成「上一次成功」。
        # 耗时记录也被清掉：队列里的工程已经删了，留着的名字再也对不上。
        for extra in (STATUS_FILENAME, LOG_FILENAME, TIMES_FILENAME,
                      MANAGED_FILENAME, WATCH_FILENAME, SHUTDOWN_FILENAME,
                      RAW_FILENAME, PROGRESS_FILENAME, RES_FILENAME,
                      STOP_FILENAME):
            full = os.path.join(queue_dir, extra)
            if os.path.isfile(full):
                try:
                    os.remove(full)
                except Exception:
                    pass
        _invalidate_times_cache()

        if not removed_blend and not removed_bat and not removed_backup and not removed_order:
            note = ""
            if skipped:
                note += "（跳过 %d 个）" % skipped
            if kept_unmanaged:
                note += "（%d 个 .blend 未加入过队列，已保留）" % len(kept_unmanaged)
            self.report({'WARNING'}, "没有可清理的内容%s" % note)
            return {'CANCELLED'}

        # 队列已清空，面板上的「最近加入 / 当前工程」也该一起归零，
        # 否则会残留一个指向已删除文件的记录。
        s = context.scene.rta
        s.queue_current = ""
        s.last_saved_path = ""
        s.last_saved_time = ""

        extras = ""
        if removed_backup:
            extras += "、%d 个备份" % removed_backup
        if removed_bat:
            extras += "、%d 个 BAT 脚本" % len(removed_bat)
        if removed_order:
            extras += "、渲染顺序记录"
        if skipped:
            extras += "；跳过 %d 个" % skipped
        if kept_unmanaged:
            extras += "；保留 %d 个未加入过队列的 .blend（未删除，需自行处理）" % len(kept_unmanaged)
        if busy_bat:
            extras += "；%d 个脚本被占用" % len(busy_bat)
        self.report({'INFO'}, "已重置：%d 个工程%s" % (removed_blend, extras))
        return {'FINISHED'}


class RTA_PT_main(Panel):
    bl_idname = "RTA_PT_main"
    bl_label = "渲染队列"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "渲染助手"

    @staticmethod
    def _draw_item(col, name, size, index, total, keep):
        item = col.row(align=True)
        item.scale_y = 0.92

        num_width = max(2, len(str(max(total, 1))))
        item.label(text="%0*d  %s" % (num_width, index + 1, name),
                   icon='CHECKMARK' if name == keep else 'BLANK1')

        cell = item.row(align=True)
        cell.alignment = 'RIGHT'
        cell.scale_y = 0.9
        cell.label(text=human_size(size))

        up = item.row(align=True)
        up.active = index > 0
        op = up.operator("rta.move_queue_file", text="", icon='TRIA_UP', emboss=False)
        op.filename = name
        op.direction = 'UP'

        down = item.row(align=True)
        down.active = index < total - 1
        op = down.operator("rta.move_queue_file", text="", icon='TRIA_DOWN', emboss=False)
        op.filename = name
        op.direction = 'DOWN'

        op = item.operator("rta.delete_queue_file", text="", icon='X', emboss=False)
        op.filename = name

    def draw(self, context):
        layout = self.layout
        layout.use_property_decorate = False

        scene = context.scene
        s = scene.rta

        queue_dir = get_queue_dir()
        entries = ordered_queue_entries(queue_dir)
        total = len(entries)
        limit = 10000 if s.show_all else QUEUE_LIST_LIMIT
        shown = entries[:limit]
        keep = queue_current_entry(scene)

        row = layout.row(align=True)
        row.scale_y = 0.9
        split = row.split(factor=0.6, align=True)
        split.label(text="%d 个工程" % total, icon='FILE_BLEND')
        cell = split.row(align=True)
        cell.alignment = 'RIGHT'
        cell.label(text=human_size(sum(item[2] for item in entries)) if total else "—")

        row = layout.row(align=True)
        row.scale_y = 1.05
        row.operator("rta.set_queue_dir",
                     text=shorten_path(queue_dir, 34) if queue_dir else "选择队列目录…",
                     icon='FILE_FOLDER')

        box = layout.box()
        head = box.row(align=True)
        head.scale_y = 0.78
        hint = head.row(align=True)
        hint.active = False
        hint.label(text="渲染顺序，点箭头调整")
        tools = head.row(align=True)
        tools.alignment = 'RIGHT'
        tools.active = total > 1
        tools.operator("rta.sort_queue_by_name", text="", icon='SORTALPHA')

        col = box.column(align=True)
        if shown:
            for index, (_mtime, name, size) in enumerate(shown):
                self._draw_item(col, name, size, index, total, keep)
            if s.show_all or total > len(shown):
                row = col.row(align=True)
                row.scale_y = 0.75
                row.prop(s, "show_all", toggle=True,
                         text=("收起（共 %d 个工程）" % total) if s.show_all
                         else ("另有 %d 个未显示，点此展开" % (total - len(shown))),
                         icon='TRIA_UP' if s.show_all else 'TRIA_DOWN')
        else:
            hint = col.row(align=True)
            hint.scale_y = 0.9
            hint.active = False
            hint.label(text="队列为空", icon='INFO')

        row = layout.row(align=True)
        row.scale_y = 0.85
        row.prop(s, "blend_filename", text="名称")

        col = layout.column(align=True)
        row = col.row(align=True)
        row.scale_y = 1.1
        row.operator("rta.add_to_queue", text="添加当前工程", icon='ADD')

        row = col.row(align=True)
        row.operator("rta.delete_other_blends", text="删除其它工程", icon='TRASH')

        row = col.row(align=True)
        row.operator("rta.reset_queue", text="重置", icon='TRASH')

        layout.separator(factor=1.0)

        col = layout.column(align=True)
        row = col.row(align=True)
        row.scale_y = 1.7
        row.operator("rta.start_render", text="开始渲染", icon='PLAY')

        row = col.row(align=True)
        row.scale_y = 0.9
        row.prop(s, "shutdown_after", text="完成后自动关机")

        # 新选项紧跟在「完成后自动关机」下面：两者都是「点下去会发生别的事」，
        # 放在一起，勾选状态一眼就能扫到。
        row = col.row(align=True)
        row.scale_y = 0.9
        row.prop(s, "quit_after_start", text="开始渲染后退出 Blender")

        # 显示粒度开关：同样属于「命令行窗口长什么样」，跟上面两项并排。
        # （两个选项都想紧贴关机框是不可能的，这里保持原有布局不动，只往下顺延一格）
        row = col.row(align=True)
        row.scale_y = 0.9
        row.prop(s, "compact_bat", text="简洁显示（只留每帧概况）")

        hint = col.row(align=True)
        hint.scale_y = 0.75
        hint.active = False
        if total:
            est_total, has_history = queue_time_estimate(
                queue_dir, [item[1] for item in entries])
            if has_history:
                hint.label(text="预计耗时约 %s · 逐个渲染" % format_seconds(est_total),
                           icon='TIME')
            else:
                hint.label(text="自动生成脚本并逐个渲染（首次渲染后开始预估耗时）", icon='INFO')
        else:
            hint.label(text="请先添加工程到队列", icon='INFO')

        if s.quit_after_start:
            warn = col.row(align=True)
            warn.scale_y = 0.72
            warn.active = False
            warn.label(text="点「开始渲染」后会退出 Blender，渲染在命令行继续", icon='ERROR')

        layout.separator(factor=0.8)

        row = layout.row(align=True)
        row.alignment = 'RIGHT'
        row.scale_y = 0.8
        row.label(text=DEV_NAME, icon='USER')


_CLASSES = [
    RTA_Properties,
    RTA_OT_set_queue_dir,
    RTA_OT_add_to_queue,
    RTA_OT_move_queue_file,
    RTA_OT_sort_queue_by_name,
    RTA_OT_delete_queue_file,
    RTA_OT_delete_other_blends,
    RTA_OT_start_render,
    RTA_OT_reset_queue,
    RTA_PT_main,
]


if _ADDON_ID:
    _CLASSES.insert(0, RTA_AddonPreferences)


def restore_queue_dir_from_config():
    """启动时用配置文件校正偏好设置。

    偏好设置存在 userpref.blend 中，只有「保存偏好」时才落盘；若未保存，重启后
    prefs.queue_dir 会退回上次落盘的旧值。旧实现只在 prefs 为空时才回填，于是旧
    值长期占位、面板显示的也一直是第一次设置的路径。这里改为：只要配置文件有值
    且与 prefs 不同，就以配置文件为准覆盖 prefs。
    """
    p = get_prefs()
    if p is None:
        return False
    try:
        current = (p.queue_dir or "").strip()
    except Exception:
        return False
    saved = _config_state["saved"]
    if not _config_state["has_file"]:
        # 完全没有配置文件（首次安装或文件被删）：把偏好里的值补写进去
        if current and not _config_state["error"]:
            persist_queue_dir(current, force=True)
        return False
    if current == saved:
        return False
    # 以配置文件为准，包括「用户主动清空目录」的情况
    _config_state["busy"] = True
    try:
        p.queue_dir = saved
    except Exception:
        return False
    finally:
        _config_state["busy"] = False
    _config_state["last"] = saved
    return True


def _restore_queue_dir_timer():
    try:
        restore_queue_dir_from_config()
    except Exception:
        pass
    return None


def register():
    try:
        if hasattr(bpy.types.Scene, "rta"):
            del bpy.types.Scene.rta
    except Exception:
        pass

    for cls in _CLASSES:
        bpy.utils.register_class(cls)

    bpy.types.Scene.rta = PointerProperty(type=RTA_Properties)

    try:
        bpy.app.timers.register(_restore_queue_dir_timer, first_interval=0.5)
    except Exception:
        pass


def unregister():
    # 先落盘待写的路径，再注销定时器：否则刚输完目录就禁用插件会丢这次修改
    try:
        flush_queue_dir_pref()
    except Exception:
        pass
    for fn in (_flush_queue_dir_pref, _restore_queue_dir_timer, _quit_blender_timer):
        try:
            if bpy.app.timers.is_registered(fn):
                bpy.app.timers.unregister(fn)
        except Exception:
            pass

    try:
        if hasattr(bpy.types.Scene, "rta"):
            del bpy.types.Scene.rta
    except Exception:
        pass

    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass


if __name__ == "__main__":
    register()
