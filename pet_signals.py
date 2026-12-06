#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
刘看山桌宠 · Windows 信号检测原型
===================================

把四条触发规则做成可运行的信号层：

    来回翻  -> backtrack        -> 需要帮忙吗？
    看完一篇 -> finished_reading -> 太棒啦，又看完一篇《xxx》
    中断    -> interrupted      -> 要继续吗？
    空闲    -> idle             -> 需要休息一下吗？

设计要点：
  * 零三方依赖，只用标准库 ctypes 调 Win32，`python pet_signals.py` 直接跑。
  * 不截屏、不读网页正文、不记录按键内容；只用「距上次输入时长 + 前台窗口 + 滚轮事件」。
  * 规则判定全部收在 SignalEngine 里，时钟由外部注入，所以逻辑可以脱离真实鼠标做确定性自检。
  * 事件以 JSON 行输出到 stdout，Electron/Tauri 侧 spawn 本进程读 stdout 即可对接。

用法：
    python pet_signals.py --selftest              # 不碰鼠标，验证四条规则与抑制逻辑
    python pet_signals.py --preset demo --debug   # 路演用低阈值，实时看信号
    python pet_signals.py --json                  # 给 UI 层消费的纯 JSON 行输出
    python pet_signals.py --ingest-port 8765      # 额外开本地入口，接浏览器扩展的真实阅读进度

退出码：0 正常 / 1 自检失败 / 2 环境不支持
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Deque, Dict, List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

# Windows 控制台默认可能是 cp936，中文直接 print 会抛 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ======================================================================
# 配置
# ======================================================================

DEFAULTS: dict = {
    "poll_interval_s": 0.25,
    "min_confidence": 0.4,
    "global_min_gap_s": 90,
    "max_wrong_before_mute": 3,
    "quiet_hours": [],
    "reading_processes": [
        "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
        "acrobat.exe", "acrord32.exe", "sumatrapdf.exe", "foxitreader.exe",
        "winword.exe", "wps.exe", "notepad.exe", "code.exe",
    ],
    "ignore_processes": [
        "keepass.exe", "keepassxc.exe", "1password.exe", "bitwarden.exe",
        "mstsc.exe", "lsass.exe",
    ],
    "rules": {
        "finished_reading": {
            "cooldown_s": 60.0, "min_down_notches": 25.0, "settle_s": 3.0,
            "finish_percent": 95.0, "min_title_len": 4, "max_idle_s": 120.0,
        },
        "backtrack": {
            "cooldown_s": 180.0, "window_s": 12.0, "min_reversals": 3,
            "min_total_notches": 6.0, "net_ratio": 0.3, "recent_scroll_s": 2.0,
        },
        "interrupted": {
            "cooldown_s": 300.0, "min_engage_s": 25.0, "engage_recent_scroll_s": 60.0,
            "away_s": 8.0, "max_idle_s": 30.0, "expire_s": 300.0,
        },
        "idle": {"cooldown_s": 600.0, "idle_s": 180.0, "grace_s": 60.0},
    },
    "messages": {
        "finished_reading": "太棒啦，又看完一篇《{title}》",
        "backtrack": "需要帮忙吗？",
        "interrupted": "要继续吗？",
        "idle": "需要休息一下吗？",
    },
}

# 发声优先级：读完的祝贺比休息提醒更值得说
RULE_PRIORITY = ("finished_reading", "backtrack", "interrupted", "idle")


def deep_merge(base: dict, patch: dict) -> dict:
    """递归合并配置，patch 覆盖 base，不修改入参。"""
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Optional[str], preset: Optional[str]) -> dict:
    cfg = dict(DEFAULTS)
    raw: dict = {}
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    presets = raw.pop("presets", {}) if isinstance(raw, dict) else {}
    raw = {k: v for k, v in raw.items() if not k.startswith("_")}
    cfg = deep_merge(cfg, raw)
    if preset:
        if preset not in presets:
            raise SystemExit(f"配置里没有预设 '{preset}'，可选：{sorted(presets)}")
        cfg = deep_merge(cfg, presets[preset])
    return cfg


# ======================================================================
# 数据结构
# ======================================================================

BROWSER_SUFFIXES = (
    " - 知乎", " - Google Chrome", " - Microsoft​ Edge", " - Microsoft Edge",
    " — Mozilla Firefox", " - Mozilla Firefox", " and 1 more page - Personal",
    " - 个人 - Microsoft Edge", " - 工作 - Microsoft Edge",
)


def clean_title(title: str) -> str:
    """去掉浏览器/应用给窗口标题加的尾巴，留下文章标题本身。"""
    t = (title or "").strip()
    changed = True
    while changed:
        changed = False
        for suf in BROWSER_SUFFIXES:
            if t.endswith(suf):
                t = t[: -len(suf)].strip()
                changed = True
    # Chrome 的「xxx - 知乎 - Google Chrome」在上面两轮就剥干净了；
    # 剩下形如「(3) 标题」的未读计数前缀也去掉
    if t.startswith("(") and ")" in t[:6]:
        head, _, rest = t.partition(")")
        if head[1:].isdigit():
            t = rest.strip()
    return t


@dataclass
class WindowInfo:
    title: str
    process: str
    hwnd: int = 0

    @property
    def key(self) -> str:
        return f"{self.process}::{self.title}"


@dataclass
class Sample:
    """一次采样：规则引擎只认这个结构，所以自检可以喂合成数据。"""
    t: float                                   # 单调时钟秒
    idle_s: float                              # 距上次任何输入的秒数
    window: Optional[WindowInfo] = None
    scrolls: List[Tuple[float, float]] = field(default_factory=list)  # (时刻, 格数) 正=向下读
    wall: float = 0.0                          # 墙上时钟，仅用于日志
    quiet: bool = False                        # 是否处于静默时段


@dataclass
class Event:
    t: float
    wall: float
    rule: str
    message: str
    confidence: float
    window_title: str
    process: str
    detail: dict = field(default_factory=dict)

    def to_json(self, hide_title: bool = False) -> str:
        title = self.window_title
        if hide_title and title:
            import hashlib
            title = "sha1:" + hashlib.sha1(title.encode("utf-8")).hexdigest()[:8]
        payload = {
            "ts": round(self.wall, 3),
            "time": datetime.fromtimestamp(self.wall).strftime("%H:%M:%S") if self.wall else "",
            "rule": self.rule,
            "message": self.message if not hide_title else self.message.replace(self.window_title, title),
            "confidence": round(self.confidence, 2),
            "window": {"title": title, "process": self.process},
            "detail": self.detail,
        }
        return json.dumps(payload, ensure_ascii=False)


@dataclass
class RuleState:
    name: str
    cooldown_s: float
    last_fired: float = -1e9
    wrong_count: int = 0
    muted: bool = False
    fired_total: int = 0


# ======================================================================
# 规则引擎：纯函数式状态机，不碰系统 API
# ======================================================================

class SignalEngine:
    """
    吃 Sample，吐 Event。

    不读系统、不读时钟、不做 IO —— 所有时间都来自 sample.t。
    这是能对四条规则做确定性自检的原因。
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        r = cfg["rules"]
        self.states: Dict[str, RuleState] = {
            name: RuleState(name, float(r[name]["cooldown_s"])) for name in RULE_PRIORITY
        }
        self.last_any_fire: float = -1e9

        # --- 滚轮滑窗 ---
        self.scroll_hist: Deque[Tuple[float, float]] = deque()
        self.last_scroll_t: float = -1e9

        # --- 阅读会话 ---
        self.cur_key: Optional[str] = None
        self.cur_window: Optional[WindowInfo] = None
        self.session_start: float = 0.0
        self.down_notches: float = 0.0          # 本会话累计向下格数
        self.last_down_t: float = -1e9          # 最后一次向下滚的时刻
        self.finished_keys: set = set()         # 已祝贺过的，避免同一篇反复恭喜

        # --- 中断候选 ---
        self.pending: Optional[dict] = None

        # --- 外部进度（浏览器扩展注入）---
        self.ext_progress: Dict[str, float] = {}
        self.ext_progress_t: Dict[str, float] = {}
        self._last_t: float = 0.0

        # --- 空闲 ---
        self.idle_announced_for: float = -1e9

    # ---------- 工具 ----------

    def _rule(self, name: str) -> dict:
        return self.cfg["rules"][name]

    def _ready(self, name: str, now: float) -> bool:
        st = self.states[name]
        if st.muted:
            return False
        if now - st.last_fired < st.cooldown_s:
            return False
        return now - self.last_any_fire >= float(self.cfg["global_min_gap_s"])

    def _is_reading_app(self, w: Optional[WindowInfo]) -> bool:
        if not w:
            return False
        return w.process.lower() in {p.lower() for p in self.cfg["reading_processes"]}

    def _is_ignored(self, w: Optional[WindowInfo]) -> bool:
        if not w:
            return False
        return w.process.lower() in {p.lower() for p in self.cfg["ignore_processes"]}

    def set_external_progress(self, key: str, percent: float, now: Optional[float] = None) -> None:
        """
        浏览器扩展汇报真实阅读进度，比滚轮推断可靠得多。

        HTTP 线程调用时不传 now，取最近一次采样的时刻（最多落后一个轮询周期），
        这样引擎内部依然没有自己的时钟，自检可以完全掌控时间。
        """
        pct = max(0.0, min(100.0, float(percent)))
        t = self._last_t if now is None else now
        if self.ext_progress.get(key) != pct:
            self.ext_progress_t[key] = t
        self.ext_progress[key] = pct

    def mark_wrong(self, rule: str) -> bool:
        """用户点「这次不准」：加长冷却，连续三次直接静音该规则。"""
        st = self.states.get(rule)
        if not st:
            return False
        st.wrong_count += 1
        st.cooldown_s *= 2.0
        if st.wrong_count >= int(self.cfg["max_wrong_before_mute"]):
            st.muted = True
        return st.muted

    # ---------- 主循环 ----------

    def feed(self, s: Sample) -> List[Event]:
        self._last_t = s.t
        self._update_scroll(s)
        self._update_session(s)

        if s.quiet or self._is_ignored(s.window):
            return []

        # 按优先级逐条判定，第一条成立就返回。
        # 不先收集再排序：_check_* 带状态副作用（标记已恭喜、消费中断候选），
        # 提前返回可以避免低优先级规则的副作用被白白消耗掉。
        for name in RULE_PRIORITY:
            if not self._ready(name, s.t):
                continue
            ev = getattr(self, f"_check_{name}")(s)
            if not ev or ev.confidence < float(self.cfg["min_confidence"]):
                continue
            st = self.states[name]
            st.last_fired = s.t
            st.fired_total += 1
            self.last_any_fire = s.t
            return [ev]
        return []

    # ---------- 状态维护 ----------

    def _update_scroll(self, s: Sample) -> None:
        for t, notches in s.scrolls:
            self.scroll_hist.append((t, notches))
            self.last_scroll_t = max(self.last_scroll_t, t)
            if notches > 0:
                self.down_notches += notches
                self.last_down_t = t
        horizon = max(float(self._rule("backtrack")["window_s"]), 30.0)
        while self.scroll_hist and s.t - self.scroll_hist[0][0] > horizon:
            self.scroll_hist.popleft()

    def _update_session(self, s: Sample) -> None:
        key = s.window.key if s.window else None
        if key == self.cur_key:
            if s.window:
                self.cur_window = s.window
            return

        # 窗口变了：先看旧会话是否构成「中断候选」
        prev_w, prev_start = self.cur_window, self.session_start
        if prev_w and self._is_reading_app(prev_w):
            r = self._rule("interrupted")
            engaged = (s.t - prev_start) >= float(r["min_engage_s"])
            scrolled = (s.t - self.last_scroll_t) <= float(r["engage_recent_scroll_s"])
            if engaged and scrolled:
                self.pending = {
                    "window": prev_w,
                    "left_at": s.t,
                    "engage_s": s.t - prev_start,
                    "notches": self.down_notches,
                }

        self.cur_key = key
        self.cur_window = s.window
        self.session_start = s.t
        self.down_notches = 0.0
        self.last_down_t = -1e9

        # 回到原窗口就不叫中断了
        if self.pending and key and self.pending["window"].key == key:
            self.pending = None

    # ---------- 规则 1：看完一篇 ----------

    def _check_finished_reading(self, s: Sample) -> Optional[Event]:
        r = self._rule("finished_reading")
        w = s.window
        if not w or not self._is_reading_app(w):
            return None
        if w.key in self.finished_keys:
            return None
        title = clean_title(w.title)
        if len(title) < int(r["min_title_len"]):
            return None
        if s.idle_s > float(r["max_idle_s"]):
            return None

        # 刚还在读就别恭喜，等页面静置一会儿。
        # 两条路径的静置基准不同：扩展看进度何时停止变化，滚轮看最后一次向下滚。
        # 不要用滚轮基准去卡扩展路径——用空格/PageDown 翻页的人根本不产生滚轮事件。
        ext = self.ext_progress.get(w.key)
        if ext is not None:
            if ext < float(r["finish_percent"]):
                return None
            settle = s.t - self.ext_progress_t.get(w.key, s.t)
            if settle < float(r["settle_s"]):
                return None
            conf, basis = 0.95, f"扩展进度 {ext:.0f}%"
        else:
            if self.last_down_t < 0:
                return None
            settle = s.t - self.last_down_t
            if settle < float(r["settle_s"]):
                return None
            if self.down_notches < float(r["min_down_notches"]):
                return None
            # 滚得越多越可信，但不给满分：窗口标题无法确认真的读完
            conf = min(0.85, 0.5 + self.down_notches / 200.0)
            basis = f"向下 {self.down_notches:.0f} 格"

        self.finished_keys.add(w.key)
        return Event(
            t=s.t, wall=s.wall, rule="finished_reading",
            message=self.cfg["messages"]["finished_reading"].format(title=title),
            confidence=conf, window_title=w.title, process=w.process,
            detail={"基于": basis, "静置秒": round(settle, 1)},
        )

    # ---------- 规则 2：来回翻 ----------

    def _check_backtrack(self, s: Sample) -> Optional[Event]:
        r = self._rule("backtrack")
        w = s.window
        if not w or not self._is_reading_app(w):
            return None

        win = float(r["window_s"])
        pts = [(t, n) for (t, n) in self.scroll_hist if s.t - t <= win]
        if len(pts) < 2:
            return None
        # 必须是「正在翻」而不是翻完走了
        if s.t - self.last_scroll_t > float(r["recent_scroll_s"]):
            return None

        total = sum(abs(n) for _, n in pts)
        net = abs(sum(n for _, n in pts))
        if total < float(r["min_total_notches"]):
            return None
        # 净位移接近 0 才算「来回」，否则只是正常往下读
        if total <= 0 or net / total > float(r["net_ratio"]):
            return None

        reversals, last_sign = 0, 0
        for _, n in pts:
            sign = 1 if n > 0 else (-1 if n < 0 else 0)
            if sign and last_sign and sign != last_sign:
                reversals += 1
            if sign:
                last_sign = sign
        if reversals < int(r["min_reversals"]):
            return None

        # 这条推断最弱（可能在对照代码、比价），给的置信度刻意压低
        conf = min(0.7, 0.35 + 0.08 * reversals)
        return Event(
            t=s.t, wall=s.wall, rule="backtrack",
            message=self.cfg["messages"]["backtrack"],
            confidence=conf, window_title=w.title, process=w.process,
            detail={"反转次数": reversals, "总格数": round(total, 1), "净/总": round(net / total, 2)},
        )

    # ---------- 规则 3：中断 ----------

    def _check_interrupted(self, s: Sample) -> Optional[Event]:
        r = self._rule("interrupted")
        p = self.pending
        if not p:
            return None

        away = s.t - p["left_at"]
        if away > float(r["expire_s"]):          # 离开太久，不再追问
            self.pending = None
            return None
        if away < float(r["away_s"]):
            return None
        # 人得还在电脑前，否则属于「空闲」管的事
        if s.idle_s > float(r["max_idle_s"]):
            return None
        # 已经回到那个窗口了，不用问
        if s.window and s.window.key == p["window"].key:
            self.pending = None
            return None

        title = clean_title(p["window"].title)
        self.pending = None
        conf = 0.75 if p["engage_s"] >= 2 * float(r["min_engage_s"]) else 0.6
        return Event(
            t=s.t, wall=s.wall, rule="interrupted",
            message=self.cfg["messages"]["interrupted"],
            confidence=conf,
            window_title=p["window"].title, process=p["window"].process,
            detail={"原窗口": title, "投入秒": round(p["engage_s"], 1), "离开秒": round(away, 1)},
        )

    # ---------- 规则 4：空闲 ----------

    def _check_idle(self, s: Sample) -> Optional[Event]:
        r = self._rule("idle")
        if s.idle_s < float(r["idle_s"]):
            self.idle_announced_for = -1e9     # 人回来了，重置
            return None
        # 同一段空闲只提醒一次
        if s.t - self.idle_announced_for < float(r["grace_s"]):
            return None
        self.idle_announced_for = s.t
        w = s.window or WindowInfo("", "")
        return Event(
            t=s.t, wall=s.wall, rule="idle",
            message=self.cfg["messages"]["idle"],
            confidence=0.9, window_title=w.title, process=w.process,
            detail={"空闲秒": round(s.idle_s, 1)},
        )


# ======================================================================
# Win32 采集层
# ======================================================================

WH_MOUSE_LL = 14
WM_MOUSEWHEEL = 0x020A
WM_QUIT = 0x0012
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

if IS_WINDOWS:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    LRESULT = ctypes.c_ssize_t
    HOOKPROC = ctypes.CFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_void_p),
        ]

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    kernel32.GetTickCount.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


class Win32Signals:
    """
    只做三件事：报空闲时长、报前台窗口、把滚轮事件丢进队列。

    低级鼠标钩子的回调必须极快返回，否则 Windows 会按 LowLevelHooksTimeout
    直接把钩子摘掉。所以回调里只有一次 append。
    """

    def __init__(self) -> None:
        self._queue: Deque[Tuple[float, float]] = deque()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._tid: int = 0
        self._hook = None
        self._ready = threading.Event()
        self.hook_error: Optional[int] = None
        self._proc_cache: Dict[int, str] = {}

    # ---------- 钩子 ----------

    def _callback(self, n_code, w_param, l_param):
        if n_code == 0 and w_param == WM_MOUSEWHEEL:
            try:
                ms = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                delta = ctypes.c_short((ms.mouseData >> 16) & 0xFFFF).value
                # Windows 的 delta 正值 = 滚轮前推 = 内容往上翻；取反后正数表示「向下读」
                with self._lock:
                    self._queue.append((time.monotonic(), -delta / 120.0))
            except Exception:
                pass
        return user32.CallNextHookEx(None, n_code, w_param, l_param)

    def _run(self) -> None:
        self._tid = kernel32.GetCurrentThreadId()
        self._hook_ref = HOOKPROC(self._callback)       # 必须持引用，否则被 GC
        self._hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._hook_ref, None, 0)
        if not self._hook:
            self.hook_error = ctypes.get_last_error()
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnhookWindowsHookEx(self._hook)
        self._hook = None

    def start(self, timeout: float = 3.0) -> bool:
        if not IS_WINDOWS:
            return False
        self._thread = threading.Thread(target=self._run, name="mouse-hook", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._hook is not None

    def stop(self) -> None:
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        if self._thread:
            self._thread.join(timeout=2.0)

    # ---------- 采样 ----------

    def drain_scrolls(self) -> List[Tuple[float, float]]:
        with self._lock:
            items = list(self._queue)
            self._queue.clear()
        return items

    @staticmethod
    def idle_seconds() -> float:
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        # GetTickCount 是 32 位，49.7 天回绕，用掩码做差
        delta = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
        return delta / 1000.0

    def _process_name(self, pid: int) -> str:
        if pid in self._proc_cache:
            return self._proc_cache[pid]
        name = ""
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            try:
                size = wintypes.DWORD(512)
                buf = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    name = os.path.basename(buf.value)
            finally:
                kernel32.CloseHandle(h)
        if len(self._proc_cache) > 256:
            self._proc_cache.clear()
        self._proc_cache[pid] = name
        return name

    def foreground_window(self) -> Optional[WindowInfo]:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return WindowInfo(title=title, process=self._process_name(pid.value), hwnd=int(hwnd))


# ======================================================================
# 本地入口：接浏览器扩展的真实阅读进度 + 用户「这次不准」反馈
# ======================================================================

def start_ingest_server(engine: SignalEngine, port: int, log: Callable[[str], None]):
    """只监听 127.0.0.1。扩展 POST 真实进度后，看完一篇不再靠滚轮推断。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _reply(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except Exception as exc:
                return self._reply(400, {"ok": False, "error": str(exc)})

            if self.path.rstrip("/") == "/signal":
                key = data.get("key") or f"{data.get('process', 'chrome.exe')}::{data.get('title', '')}"
                engine.set_external_progress(key, data.get("percent", 0))
                log(f"[ingest] 阅读进度 {data.get('percent')}% <- {data.get('title', '')[:40]}")
                return self._reply(200, {"ok": True})

            if self.path.rstrip("/") == "/feedback":
                rule = data.get("rule", "")
                muted = engine.mark_wrong(rule)
                log(f"[ingest] 反馈不准 rule={rule} 已静音={muted}")
                return self._reply(200, {"ok": True, "muted": muted})

            return self._reply(404, {"ok": False})

        def do_GET(self):
            if self.path.rstrip("/") == "/health":
                return self._reply(200, {"ok": True, "rules": list(engine.states)})
            return self._reply(404, {"ok": False})

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, name="ingest", daemon=True).start()
    return srv


# ======================================================================
# 静默时段
# ======================================================================

def _hm(text: str) -> int:
    h, _, m = text.partition(":")
    return int(h) * 60 + int(m or 0)


def in_quiet_hours(cfg: dict, wall: float) -> bool:
    spans = cfg.get("quiet_hours") or []
    if not spans:
        return False
    now = datetime.fromtimestamp(wall)
    cur = now.hour * 60 + now.minute
    for span in spans:
        try:
            start, end = _hm(span[0]), _hm(span[1])
        except Exception:
            continue
        if start <= end:
            if start <= cur < end:
                return True
        elif cur >= start or cur < end:   # 跨午夜
            return True
    return False


# ======================================================================
# 实时监听
# ======================================================================

def run_monitor(cfg: dict, args) -> int:
    if not IS_WINDOWS:
        print("只能在 Windows 上采集真实信号；逻辑验证请用 --selftest", file=sys.stderr)
        return 2

    def log(msg: str) -> None:
        # --json 保护的是 stdout 的纯净度，不该把诊断一起关掉：
        # 对接 Electron 时正是「stdout 收事件 + stderr 看调参」这个组合。
        if args.debug or not args.json:
            print(msg, file=sys.stderr, flush=True)

    sig = Win32Signals()
    hook_ok = sig.start()
    if not hook_ok:
        log(f"[warn] 鼠标钩子未装上（err={sig.hook_error}），"
            f"来回翻 / 看完一篇 本次不可用，空闲 / 中断 仍然有效")

    engine = SignalEngine(cfg)
    srv = None
    if args.ingest_port:
        srv = start_ingest_server(engine, args.ingest_port, log)
        log(f"[ingest] http://127.0.0.1:{args.ingest_port}  POST /signal /feedback  GET /health")

    events_path = args.events
    log(f"[start] 轮询 {cfg['poll_interval_s']}s  预设={args.preset or 'default'}  "
        f"钩子={'ok' if hook_ok else 'off'}  事件文件={events_path}")
    log("[start] 规则阈值：" + json.dumps(
        {k: {kk: vv for kk, vv in v.items() if kk != 'cooldown_s'} for k, v in cfg["rules"].items()},
        ensure_ascii=False))

    t0 = time.monotonic()
    next_debug = 0.0
    count = 0
    try:
        while True:
            now = time.monotonic()
            if args.duration and now - t0 >= args.duration:
                break
            wall = time.time()
            sample = Sample(
                t=now,
                idle_s=sig.idle_seconds(),
                window=sig.foreground_window(),
                scrolls=sig.drain_scrolls(),
                wall=wall,
                quiet=in_quiet_hours(cfg, wall),
            )
            for ev in engine.feed(sample):
                count += 1
                line = ev.to_json(hide_title=args.no_titles)
                if args.json:
                    print(line, flush=True)
                else:
                    print(f"{datetime.fromtimestamp(ev.wall):%H:%M:%S}  [{ev.rule}] "
                          f"{ev.message}   conf={ev.confidence:.2f} {ev.detail}", flush=True)
                if events_path:
                    with open(events_path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")

            if args.debug and now >= next_debug:
                next_debug = now + 2.0
                w = sample.window
                log(f"[dbg] idle={sample.idle_s:6.1f}s  down={engine.down_notches:5.1f}格  "
                    f"滚轮窗口={len(engine.scroll_hist)}  中断候选={'有' if engine.pending else '无'}  "
                    f"[{(w.process if w else '?'):<14}] {(w.title[:42] if w else '')}")

            time.sleep(float(cfg["poll_interval_s"]))
    except KeyboardInterrupt:
        log("\n[stop] 收到 Ctrl+C")
    finally:
        if srv:
            srv.shutdown()
        sig.stop()

    fired = {k: v.fired_total for k, v in engine.states.items() if v.fired_total}
    log(f"[done] 运行 {time.monotonic() - t0:.1f}s  触发 {count} 次  明细={fired or '无'}")
    return 0


# ======================================================================
# 自检：不碰鼠标，用合成样本验证规则与抑制逻辑
# ======================================================================

def _cfg(**rule_over) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    cfg["global_min_gap_s"] = 0.0
    for name, patch in rule_over.items():
        if name in cfg["rules"]:
            cfg["rules"][name].update(patch)
        else:
            cfg[name] = patch
    return cfg


ARTICLE = WindowInfo("如何评价刘看山这个 IP - 知乎 - Google Chrome", "chrome.exe")
OTHER = WindowInfo("资源管理器", "explorer.exe")


def selftest() -> int:
    results: List[Tuple[bool, str]] = []

    def check(cond: bool, label: str) -> None:
        results.append((bool(cond), label))

    def rules_of(events: List[Event]) -> List[str]:
        return [e.rule for e in events]

    # --- 标题清洗 ---
    check(clean_title("如何评价刘看山这个 IP - 知乎 - Google Chrome") == "如何评价刘看山这个 IP",
          "标题清洗：剥掉浏览器与站点后缀")
    check(clean_title("(3) 深度学习入门 - 知乎") == "深度学习入门",
          "标题清洗：剥掉未读计数前缀")

    # --- 规则 1：看完一篇 ---
    cfg = _cfg(finished_reading={"min_down_notches": 8.0, "settle_s": 1.5})
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=1.0, idle_s=0.1, window=ARTICLE))
    for i, t in enumerate([2.0, 3.0, 4.0]):
        eng.feed(Sample(t=t, idle_s=0.1, window=ARTICLE, scrolls=[(t, 4.0)]))
    got = eng.feed(Sample(t=6.0, idle_s=0.2, window=ARTICLE))
    check("finished_reading" in rules_of(got), "看完一篇：滚够 12 格后静置 2s 触发")
    check(got and "刘看山" in got[0].message, "看完一篇：文案带上文章标题")
    again = eng.feed(Sample(t=8.0, idle_s=0.2, window=ARTICLE))
    check(not again, "看完一篇：同一篇不重复恭喜")

    # --- 规则 1 反例：还在滚就不该恭喜 ---
    eng = SignalEngine(_cfg(finished_reading={"min_down_notches": 8.0, "settle_s": 3.0}))
    eng.feed(Sample(t=1.0, idle_s=0.1, window=ARTICLE))
    for t in [2.0, 3.0, 4.0]:
        eng.feed(Sample(t=t, idle_s=0.1, window=ARTICLE, scrolls=[(t, 4.0)]))
    check(not eng.feed(Sample(t=4.5, idle_s=0.1, window=ARTICLE)),
          "看完一篇：静置不足时不触发")

    # --- 规则 1 升级路径：扩展进度直接判定 ---
    cfg = _cfg(finished_reading={"min_down_notches": 999.0, "settle_s": 1.0})
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=1.0, idle_s=0.1, window=ARTICLE))
    eng.feed(Sample(t=2.0, idle_s=0.1, window=ARTICLE, scrolls=[(2.0, 1.0)]))
    eng.set_external_progress(ARTICLE.key, 97)
    got = eng.feed(Sample(t=4.0, idle_s=0.1, window=ARTICLE))
    check("finished_reading" in rules_of(got) and got[0].confidence >= 0.9,
          "看完一篇：扩展汇报 97% 时高置信触发，且不依赖滚轮阈值")

    # --- 规则 1：键盘翻页（全程无滚轮事件）也要能判定读完 ---
    eng = SignalEngine(_cfg(finished_reading={"min_down_notches": 8.0, "settle_s": 1.0}))
    eng.feed(Sample(t=1.0, idle_s=0.1, window=ARTICLE))
    eng.set_external_progress(ARTICLE.key, 100)
    check(not eng.feed(Sample(t=1.5, idle_s=0.1, window=ARTICLE)),
          "看完一篇：进度刚跳到 100% 时还在静置期，先不说话")
    got = eng.feed(Sample(t=3.0, idle_s=0.1, window=ARTICLE))
    check("finished_reading" in rules_of(got),
          "看完一篇：空格/PageDown 翻页无滚轮事件，靠扩展进度仍能触发")

    # --- 规则 2：来回翻 ---
    cfg = _cfg(finished_reading={"min_down_notches": 999.0},
               backtrack={"window_s": 10.0, "min_reversals": 3, "min_total_notches": 4.0})
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=1.0, idle_s=0.1, window=ARTICLE))
    for t, n in [(2.0, 2.0), (3.0, -2.0), (4.0, 2.0)]:
        eng.feed(Sample(t=t, idle_s=0.1, window=ARTICLE, scrolls=[(t, n)]))
    got = eng.feed(Sample(t=5.0, idle_s=0.1, window=ARTICLE, scrolls=[(5.0, -2.0)]))
    check("backtrack" in rules_of(got), "来回翻：4 次方向反转触发")
    check(got and got[0].confidence <= 0.7, "来回翻：置信度被刻意压低（最弱推断）")

    # --- 规则 2 反例：正常往下读不该触发 ---
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=1.0, idle_s=0.1, window=ARTICLE))
    out: List[Event] = []
    for t in [2.0, 3.0, 4.0, 5.0, 6.0]:
        out += eng.feed(Sample(t=t, idle_s=0.1, window=ARTICLE, scrolls=[(t, 3.0)]))
    check("backtrack" not in rules_of(out), "来回翻：单向滚动不误报")

    # --- 规则 3：中断 ---
    cfg = _cfg(finished_reading={"min_down_notches": 999.0},
               interrupted={"min_engage_s": 5.0, "away_s": 3.0})
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    eng.feed(Sample(t=6.0, idle_s=0.1, window=ARTICLE, scrolls=[(6.0, 3.0)]))
    eng.feed(Sample(t=10.0, idle_s=0.1, window=OTHER))
    check(eng.pending is not None, "中断：投入 10s 后切走，生成中断候选")
    check(not eng.feed(Sample(t=11.0, idle_s=0.5, window=OTHER)), "中断：离开 1s 不追问")
    got = eng.feed(Sample(t=14.0, idle_s=0.5, window=OTHER))
    check("interrupted" in rules_of(got), "中断：离开超过 3s 且人还在电脑前才追问")

    # --- 规则 3 反例一：切回去就不问 ---
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    eng.feed(Sample(t=6.0, idle_s=0.1, window=ARTICLE, scrolls=[(6.0, 3.0)]))
    eng.feed(Sample(t=10.0, idle_s=0.1, window=OTHER))
    eng.feed(Sample(t=11.0, idle_s=0.1, window=ARTICLE))
    check(not eng.feed(Sample(t=14.0, idle_s=0.1, window=ARTICLE)), "中断：很快切回原文不追问")

    # --- 规则 3 反例二：人离开了交给空闲规则 ---
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    eng.feed(Sample(t=6.0, idle_s=0.1, window=ARTICLE, scrolls=[(6.0, 3.0)]))
    eng.feed(Sample(t=10.0, idle_s=0.1, window=OTHER))
    got = eng.feed(Sample(t=20.0, idle_s=60.0, window=OTHER))
    check("interrupted" not in rules_of(got), "中断：人已离开时不抢空闲规则的活")

    # --- 规则 4：空闲 ---
    cfg = _cfg(idle={"idle_s": 15.0, "grace_s": 45.0, "cooldown_s": 30.0})
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    got = eng.feed(Sample(t=20.0, idle_s=20.0, window=ARTICLE))
    check("idle" in rules_of(got), "空闲：超过 15s 触发")
    check(not eng.feed(Sample(t=22.0, idle_s=22.0, window=ARTICLE)), "空闲：同一段空闲只提醒一次")

    # --- 抑制一：全局间隔 ---
    cfg = _cfg(idle={"idle_s": 15.0}, backtrack={"min_total_notches": 4.0})
    cfg["global_min_gap_s"] = 600.0
    eng = SignalEngine(cfg)
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    first = eng.feed(Sample(t=20.0, idle_s=20.0, window=ARTICLE))
    second: List[Event] = []
    for t, n in [(30.0, 2.0), (31.0, -2.0), (32.0, 2.0), (33.0, -2.0)]:
        second += eng.feed(Sample(t=t, idle_s=0.1, window=ARTICLE, scrolls=[(t, n)]))
    check(len(first) == 1 and not second, "抑制：全局最小间隔内不说第二句")

    # --- 抑制二：静默时段 ---
    eng = SignalEngine(_cfg(idle={"idle_s": 15.0}))
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    check(not eng.feed(Sample(t=20.0, idle_s=20.0, window=ARTICLE, quiet=True)),
          "抑制：静默时段完全闭嘴")

    # --- 抑制三：三次「不准」直接静音该规则 ---
    eng = SignalEngine(_cfg(idle={"idle_s": 15.0}))
    for _ in range(3):
        eng.mark_wrong("idle")
    eng.feed(Sample(t=0.0, idle_s=0.1, window=ARTICLE))
    check(eng.states["idle"].muted and not eng.feed(Sample(t=20.0, idle_s=20.0, window=ARTICLE)),
          "抑制：连续三次反馈不准后静音该规则")

    # --- 抑制四：敏感应用整体跳过 ---
    eng = SignalEngine(_cfg(idle={"idle_s": 15.0}))
    pw = WindowInfo("保险库", "keepassxc.exe")
    eng.feed(Sample(t=0.0, idle_s=0.1, window=pw))
    check(not eng.feed(Sample(t=20.0, idle_s=20.0, window=pw)), "抑制：黑名单应用前台时不触发")

    # --- 静默时段解析 ---
    cfg_q = {"quiet_hours": [["23:30", "07:30"]]}
    midnight = datetime(2026, 12, 3, 1, 0).timestamp()
    noon = datetime(2026, 12, 3, 12, 0).timestamp()
    check(in_quiet_hours(cfg_q, midnight) and not in_quiet_hours(cfg_q, noon),
          "静默时段：跨午夜区间判断正确")

    # --- 系统 API 探测（失败只提示，不计入逻辑结论）---
    api_notes: List[str] = []
    if IS_WINDOWS:
        try:
            idle = Win32Signals.idle_seconds()
            api_notes.append(f"GetLastInputInfo -> idle={idle:.1f}s")
        except Exception as exc:
            api_notes.append(f"GetLastInputInfo 失败：{exc}")
        probe = Win32Signals()
        try:
            w = probe.foreground_window()
            api_notes.append(f"前台窗口 -> [{w.process if w else '?'}] {(w.title[:30] if w else '')}")
        except Exception as exc:
            api_notes.append(f"前台窗口失败：{exc}")
        ok = probe.start()
        api_notes.append(f"低级鼠标钩子 -> {'已装载' if ok else f'失败 err={probe.hook_error}'}")
        probe.stop()
    else:
        api_notes.append("非 Windows 环境，跳过系统 API 探测")

    passed = sum(1 for ok, _ in results if ok)
    for ok, label in results:
        print(f"  {'[PASS]' if ok else '[FAIL]'} {label}")
    print("\n系统 API 探测：")
    for note in api_notes:
        print(f"  - {note}")
    print(f"\n规则逻辑自检：{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


# ======================================================================
# 入口
# ======================================================================

def build_parser() -> argparse.ArgumentParser:
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(
        description="刘看山桌宠 · Windows 信号检测原型（四条触发规则）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  python pet_signals.py --selftest\n"
               "  python pet_signals.py --preset demo --debug\n"
               "  python pet_signals.py --json --ingest-port 8765\n",
    )
    p.add_argument("--selftest", action="store_true",
                   help="用合成样本验证四条规则与抑制逻辑，不需要真实鼠标操作")
    p.add_argument("--config", default=os.path.join(here, "config.json"),
                   help="配置文件路径，缺失则用内置默认值")
    p.add_argument("--preset", default=None, help="配置里的预设名，如 demo / normal")
    p.add_argument("--json", action="store_true",
                   help="stdout 只输出 JSON 行，供 Electron/Tauri 侧消费")
    p.add_argument("--debug", action="store_true", help="每 2s 打一次信号快照，用于调阈值")
    p.add_argument("--duration", type=float, default=0.0, help="运行秒数，0 表示直到 Ctrl+C")
    p.add_argument("--events", default=os.path.join(here, "events.jsonl"),
                   help="事件落盘路径，传空字符串关闭")
    p.add_argument("--ingest-port", type=int, default=0,
                   help="开本地 HTTP 入口，接浏览器扩展的真实阅读进度和用户反馈")
    p.add_argument("--no-titles", action="store_true",
                   help="隐私模式：输出里把窗口标题换成哈希")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return selftest()
    cfg = load_config(args.config, args.preset)
    return run_monitor(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
