#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
刘看山桌宠 · 大脑进程
======================

把已验证的两层逻辑接成一个常驻进程，Electron 只当显示层：

    pet_signals.SignalEngine  判断「什么时候值得开口」
    interaction.Arbiter       判断「谁占用气泡、哪些芯片能点」
    本模块                     负责动画编排、调用 zhihu-cli、额度记账

协议：和 Electron 之间走 stdin/stdout 的 JSON 行（NDJSON）。
stdout 只有协议数据，日志全部走 stderr。

  收（stdin）                      发（stdout）
  {"cmd":"click"}                  {"ev":"bubble", ...}
  {"cmd":"chip","id":"ask_core"}   {"ev":"anim","name":"greet"}
  {"cmd":"chip","id":"ask_free",   {"ev":"stream","delta":"..."}
       "text":"用户输入"}           {"ev":"stream_end"}
  {"cmd":"dismiss"}                {"ev":"dismiss"}
  {"cmd":"feedback","rule":"..."}  {"ev":"quota","data":{...}}
  {"cmd":"demo","rule":"idle"}     {"ev":"ready","anims":[...]}
  {"cmd":"quit"}                   {"ev":"toast","text":"..."}

路演保障：--offline 用本地缓存回答，完全不碰接口；
         {"cmd":"demo","rule":"backtrack"} 手动触发任一场景。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pet_signals as ps
from interaction import Arbiter, Action, L0, L1, L2

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg: str) -> None:
    print(f"[daemon] {msg}", file=sys.stderr, flush=True)


def emit(ev: str, **kw) -> None:
    """发一条协议行。stdout 只能有这个。"""
    print(json.dumps({"ev": ev, **kw}, ensure_ascii=False), flush=True)


# ----------------------------------------------------------------------
# 动画编排：把信号和交互状态映射到 6 个素材动作
# ----------------------------------------------------------------------

ANIM_FOR_RULE = {
    "finished_reading": "greet",    # 打招呼：祝贺读完
    "backtrack": "working",         # 电脑：我看看
    "interrupted": "sway",          # 晃悠：等你回来
    "idle": "sleepy",               # 瞌睡：你不在我也困了
}
ANIM_THINKING = "working"
ANIM_DEFAULT = "idle"
ANIM_GREET = "greet"
ANIM_PLAY = "play"


# ----------------------------------------------------------------------
# 额度记账：本地计数，归零前就禁用芯片，而不是点下去报错
# ----------------------------------------------------------------------

class QuotaBook:
    def __init__(self, cli: Optional[str], offline: bool):
        self.cli = cli
        self.offline = offline
        self.left: Dict[str, int] = {}
        self.total: Dict[str, int] = {}
        self.lock = threading.Lock()

    # 离线演示不消耗任何额度，所以闸门不能按「剩 0」把芯片锁死 ——
    # 否则路演时整个气泡没有一个能点，演示直接没法做。
    OFFLINE_SENTINEL = 99

    def refresh(self) -> bool:
        """启动时拉一次真实额度。失败不致命，按保守默认值继续。"""
        if self.offline or not self.cli:
            with self.lock:
                self.left = {k: self.OFFLINE_SENTINEL
                             for k in ("zhida_openai", "zhihu_search", "hot_list")}
                self.total = dict(self.left)
            return False
        try:
            env = dict(os.environ)
            env.pop("ZHIHU_ACCESS_SECRET", None)   # 用密钥链里的凭证，不用被覆盖的环境变量
            out = subprocess.run([self.cli, "quota"], capture_output=True,
                                 timeout=30, env=env).stdout.decode("utf-8", "replace")
            data = json.loads(out).get("Data") or []
            with self.lock:
                for item in data:
                    self.left[item["APIID"]] = int(item["RemainingQuota"])
                    self.total[item["APIID"]] = int(item["TotalQuota"])
            return True
        except Exception as exc:
            log(f"额度查询失败（按保守值继续）：{exc}")
            with self.lock:
                self.left.setdefault("zhida_openai", 1)
                self.left.setdefault("zhihu_search", 3)
                self.left.setdefault("hot_list", 1)
            return False

    def snapshot(self) -> Dict[str, int]:
        with self.lock:
            return dict(self.left)

    def spend(self, api: str) -> None:
        if not api or self.offline:
            return
        with self.lock:
            if api in self.left:
                self.left[api] = max(0, self.left[api] - 1)

    def describe(self) -> dict:
        with self.lock:
            if self.offline:
                return {"offline": True}
            return {k: {"left": v, "total": self.total.get(k, v)} for k, v in self.left.items()}


# ----------------------------------------------------------------------
# 回答执行：直答流式 / 知乎搜索 / 热榜，全部可离线回放
# ----------------------------------------------------------------------

class Responder:
    """
    执行层。把 Action 变成真实输出，逐字 emit 给气泡。

    缓存按 (kind, query) 记，重复点击不重复花额度；
    --offline 时只读缓存，一次接口都不调 —— 路演兜底就靠这个。
    """

    def __init__(self, cli: Optional[str], quota: QuotaBook,
                 cache_path: pathlib.Path, offline: bool):
        self.cli = cli
        self.quota = quota
        self.offline = offline
        self.cache_path = cache_path
        self.cache: Dict[str, str] = {}
        if cache_path.is_file():
            try:
                self.cache = json.loads(cache_path.read_text(encoding="utf-8"))
                log(f"已载入回答缓存 {len(self.cache)} 条")
            except Exception as exc:
                log(f"缓存读取失败：{exc}")

    def _key(self, action: Action) -> str:
        return f"{action.kind}|{action.query}"

    def _save(self) -> None:
        try:
            self.cache_path.write_text(
                json.dumps(self.cache, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:
            log(f"缓存写入失败：{exc}")

    def run(self, action: Action, on_done) -> None:
        threading.Thread(target=self._run, args=(action, on_done), daemon=True).start()

    def _run(self, action: Action, on_done) -> None:
        try:
            key = self._key(action)
            if key in self.cache:
                self._replay(self.cache[key])
                return
            if self.offline or not self.cli:
                emit("stream", delta="（离线演示模式，这个问题还没有缓存答案）")
                return
            if action.api and self.quota.snapshot().get(action.api, 0) <= 0:
                emit("stream", delta="这项额度今天用完了，明天再聊")
                return

            if action.kind == "answer":
                text = self._answer(action)
            elif action.kind == "search":
                text = self._search(action)
            elif action.kind == "hot":
                text = self._hot()
            else:
                text = ""
            if text:
                self.cache[key] = text
                self._save()
        except Exception as exc:
            log(f"执行失败：{exc}")
            emit("stream", delta=f"（出了点问题：{exc}）")
        finally:
            emit("stream_end")
            emit("quota", data=self.quota.describe())
            on_done()

    def _replay(self, text: str, cps: float = 28.0) -> None:
        """缓存命中时按打字机速度回放，观感和真实流式一致。"""
        for ch in text:
            emit("stream", delta=ch)
            time.sleep(1.0 / cps)

    def _env(self) -> dict:
        env = dict(os.environ)
        env.pop("ZHIHU_ACCESS_SECRET", None)
        return env

    def _answer(self, action: Action) -> str:
        """直答流式：读一个字就推一个字，首字约 1.7s 后气泡就开始动。"""
        self.quota.spend(action.api)
        p = subprocess.Popen(
            [self.cli, "answer", "--query", action.query, "--stream", "--output", "text"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._env(), bufsize=0)
        buf = bytearray()
        acc: List[str] = []
        while True:
            b = p.stdout.read(1)
            if not b:
                break
            buf += b
            # UTF-8 多字节要凑齐再解码，否则中文会碎
            try:
                s = buf.decode("utf-8")
            except UnicodeDecodeError:
                continue
            buf.clear()
            acc.append(s)
            emit("stream", delta=s)
        p.wait(timeout=10)
        if not acc:
            err = p.stderr.read().decode("utf-8", "replace")[:200]
            emit("stream", delta=f"（直答没有返回内容：{err}）")
        return "".join(acc)

    def _search(self, action: Action) -> str:
        self.quota.spend(action.api)
        out = subprocess.run(
            [self.cli, "search", "zhihu", "--query", action.query, "--count", "3"],
            capture_output=True, timeout=60, env=self._env()
        ).stdout.decode("utf-8", "replace")
        items = []
        try:
            data = json.loads(out).get("Data") or {}
            items = data.get("Items") or data.get("items") or []
        except Exception:
            pass
        if not items:
            text = "没搜到合适的内容"
        else:
            lines = ["知乎上有这些："]
            for it in items[:3]:
                title = (it.get("Title") or "").strip()
                author = (it.get("AuthorName") or "").strip()
                lines.append(f"· {title}" + (f" —— {author}" if author else ""))
            text = "\n".join(lines)
        self._replay(text)
        return text

    def _hot(self) -> str:
        self.quota.spend("hot_list")
        out = subprocess.run([self.cli, "hot", "--limit", "5"],
                             capture_output=True, timeout=60,
                             env=self._env()).stdout.decode("utf-8", "replace")
        items = []
        try:
            data = json.loads(out).get("Data") or {}
            items = data.get("Items") or data.get("items") or data if isinstance(data, list) else items
        except Exception:
            pass
        if not items:
            text = "热榜暂时拿不到"
        else:
            lines = ["今天知乎在聊："]
            for it in (items or [])[:5]:
                t = it.get("Title") or it.get("title") or ""
                if t:
                    lines.append(f"· {t}")
            text = "\n".join(lines)
        self._replay(text)
        return text


# ----------------------------------------------------------------------
# 主循环
# ----------------------------------------------------------------------

def find_cli() -> Optional[str]:
    cand = pathlib.Path.home() / ".box-agent-kanshan" / "cli" / "zhihu" / "current" / "zhihu-cli.exe"
    if cand.is_file():
        return str(cand)
    env = os.environ.get("ZHIHU_CLI")
    if env and pathlib.Path(env).is_file():
        return env
    return None


def focus_window(title: str) -> bool:
    """「回到刚才」靠这个：按标题找回原窗口并前置，零额度。"""
    if not ps.IS_WINDOWS or not title:
        return False
    try:
        from ctypes import wintypes
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value == title:
                    found.append(hwnd)
                    return False
            return True

        user32.EnumWindows(cb, 0)
        if not found:
            return False
        user32.ShowWindow(found[0], 9)          # SW_RESTORE
        user32.SetForegroundWindow(found[0])
        return True
    except Exception as exc:
        log(f"窗口前置失败：{exc}")
        return False


class Daemon:
    def __init__(self, args):
        self.args = args
        self.cfg = ps.load_config(str(HERE / "config.json"), args.preset)
        self.engine = ps.SignalEngine(self.cfg)
        self.cli = None if args.offline else find_cli()
        self.quota = QuotaBook(self.cli, args.offline)
        self.quota.refresh()
        self.arbiter = Arbiter(quota_provider=self.quota.snapshot)
        self.responder = Responder(self.cli, self.quota,
                                   HERE / "answer_cache.json", args.offline)
        self.cmds: queue.Queue = queue.Queue()
        self.running = True
        self.base_gap = float(self.cfg["global_min_gap_s"])

    # ---------- stdin 读取 ----------

    def _stdin_loop(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                self.cmds.put(json.loads(line))
            except Exception as exc:
                log(f"收到非法指令：{line[:80]} ({exc})")

    # ---------- 气泡输出 ----------

    def _send_bubble(self, bubble, anim: Optional[str] = None) -> None:
        emit("bubble",
             source=bubble.source, rule=bubble.rule, text=bubble.text,
             context=bubble.context,
             chips=[{"id": c.id, "label": c.label, "tier": c.tier,
                     "enabled": c.enabled, "reason": c.disabled_reason}
                    for c in bubble.chips])
        if anim:
            emit("anim", name=anim)

    # ---------- 浏览器扩展通道 ----------

    def start_ingest(self, port: int) -> None:
        """
        接知乎页面的真实阅读进度。只监听 127.0.0.1。

        扩展送的是 document.title，窗口标题还会被浏览器加上「- 知乎 - Google Chrome」
        之类的尾巴，直接拿去比对必然对不上。所以这里按清洗后的标题去匹配
        当前前台窗口，匹配上就用窗口自己的 key 写进度。
        """
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        daemon = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _json(self, code, obj):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                self._json(200, {"ok": True})

            def do_GET(self):
                if self.path.rstrip("/") == "/health":
                    return self._json(200, {"ok": True, "state": daemon.arbiter.state})
                return self._json(404, {"ok": False})

            def do_POST(self):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    data = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except Exception as exc:
                    return self._json(400, {"ok": False, "error": str(exc)})

                path = self.path.rstrip("/")
                if path == "/progress":
                    title = (data.get("title") or "").strip()
                    pct = data.get("percent", 0)
                    w = daemon.engine.cur_window
                    matched = None
                    if w and title:
                        a, b = ps.clean_title(w.title), ps.clean_title(title)
                        if a and b and (a == b or a.startswith(b) or b.startswith(a)):
                            matched = w.key
                    if matched:
                        daemon.engine.set_external_progress(matched, pct)
                        return self._json(200, {"ok": True, "matched": True, "percent": pct})
                    # 没匹配上也记一笔，等用户切回那个标签页时还能用
                    daemon.engine.set_external_progress(f"chrome.exe::{title}", pct)
                    return self._json(200, {"ok": True, "matched": False})

                if path == "/feedback":
                    muted = daemon.engine.mark_wrong(data.get("rule", ""))
                    return self._json(200, {"ok": True, "muted": muted})

                return self._json(404, {"ok": False})

            def log_message(self, *_a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=srv.serve_forever, name="ingest", daemon=True).start()
        log(f"扩展通道 http://127.0.0.1:{port}  POST /progress /feedback")

    def _handle_cmd(self, cmd: dict, now: float) -> None:
        kind = cmd.get("cmd")

        if kind == "click":
            ctx = {}
            w = self.engine.cur_window
            if w:
                ctx = {"title": ps.clean_title(w.title), "raw_title": w.title,
                       "process": w.process}
            b = self.arbiter.on_click(now, ctx)
            self._send_bubble(b, ANIM_GREET if b.rule == "manual" else None)

        elif kind == "chip":
            action = self.arbiter.on_chip(cmd.get("id", ""), now, cmd.get("text", ""))
            if action is None:
                emit("toast", text="这个按钮现在用不了")
                return
            if action.kind == "focus":
                title = self.arbiter.bubble.context.get("raw_title", "") if self.arbiter.bubble else ""
                ok = focus_window(title or cmd.get("title", ""))
                emit("toast", text="带你回去啦" if ok else "没找到刚才那个窗口")
                emit("anim", name=ANIM_DEFAULT)
                emit("dismiss")
                return
            if action.kind == "local":
                if action.chip_id == "mute":
                    self.engine.states["idle"].muted = True
                    emit("toast", text="好，我安静一会儿")
                emit("anim", name=ANIM_DEFAULT)
                emit("dismiss")
                return
            # answer / search / hot：进入思考动画 + 流式输出
            emit("stream_begin", tier=action.tier, query=action.query)
            emit("anim", name=ANIM_THINKING)
            self.responder.run(action, lambda: self._on_answer_done())

        elif kind == "dismiss":
            self.arbiter.on_dismiss(now, by_user=True)
            emit("anim", name=ANIM_DEFAULT)
            emit("dismiss")

        elif kind == "feedback":
            rule = cmd.get("rule", "")
            muted = self.engine.mark_wrong(rule)
            emit("toast", text="记住了，这种情况我少说" + ("，这条先关掉" if muted else ""))
            self.arbiter.on_dismiss(now, by_user=True)
            emit("dismiss")

        elif kind == "demo":
            # 路演手动触发：现场很难自然复现四个场景
            rule = cmd.get("rule", "finished_reading")
            w = self.engine.cur_window
            ctx = {"title": ps.clean_title(w.title) if w else "知乎黑客松 S3",
                   "raw_title": w.title if w else "",
                   "process": w.process if w else ""}
            if rule == "idle":
                ctx = {}
            b = self.arbiter.on_signal(rule, ctx, now, pinned=True)
            if b:
                # 锁住，避免真实信号在演示过程中把气泡顶掉
                self.arbiter.pin(now, float(cmd.get("pin_s", 15)))
                self._send_bubble(b, ANIM_FOR_RULE.get(rule, ANIM_DEFAULT))
            else:
                emit("toast", text="现在正忙着，稍后再演示这条")

        elif kind == "play":
            emit("anim", name=ANIM_PLAY)

        elif kind == "quota":
            emit("quota", data=self.quota.describe())

        elif kind == "quit":
            self.running = False

    def _on_answer_done(self) -> None:
        self.arbiter.on_answer_done(time.monotonic())
        emit("anim", name=ANIM_DEFAULT)

    # ---------- 运行 ----------

    def run(self) -> int:
        if not ps.IS_WINDOWS:
            log("非 Windows，信号采集不可用")
            return 2

        sig = ps.Win32Signals()
        hook_ok = sig.start()
        if not hook_ok:
            log(f"鼠标钩子未装载(err={sig.hook_error})：来回翻/看完一篇降级，空闲/中断仍可用")

        threading.Thread(target=self._stdin_loop, name="stdin", daemon=True).start()

        if self.args.ingest_port:
            self.start_ingest(self.args.ingest_port)

        emit("ready",
             anims=sorted(p.stem for p in (HERE / "assets" / "anim").glob("*.gif")),
             hook=hook_ok, offline=bool(self.args.offline),
             cli=bool(self.cli), preset=self.args.preset or "default")
        emit("quota", data=self.quota.describe())
        emit("anim", name=ANIM_DEFAULT)
        log(f"启动完成 preset={self.args.preset or 'default'} offline={self.args.offline} "
            f"cli={'有' if self.cli else '无'} hook={'ok' if hook_ok else 'off'}")

        interval = float(self.cfg["poll_interval_s"])
        try:
            while self.running:
                now = time.monotonic()

                while True:
                    try:
                        self._handle_cmd(self.cmds.get_nowait(), now)
                    except queue.Empty:
                        break

                # 用户没在交互时才采信号；退让倍数由仲裁层给
                self.cfg["global_min_gap_s"] = self.base_gap * self.arbiter.gap_multiplier()
                sample = ps.Sample(
                    t=now, idle_s=sig.idle_seconds(), window=sig.foreground_window(),
                    scrolls=sig.drain_scrolls(), wall=time.time(),
                    quiet=ps.in_quiet_hours(self.cfg, time.time()),
                )
                for ev in self.engine.feed(sample):
                    ctx = {"title": ps.clean_title(ev.window_title),
                           "raw_title": ev.window_title, "process": ev.process}
                    b = self.arbiter.on_signal(ev.rule, ctx, now)
                    if b:
                        emit("signal", rule=ev.rule, confidence=ev.confidence, detail=ev.detail)
                        self._send_bubble(b, ANIM_FOR_RULE.get(ev.rule, ANIM_DEFAULT))

                reason = self.arbiter.tick(now)
                if reason:
                    emit("dismiss", reason=reason)
                    emit("anim", name=ANIM_DEFAULT)

                time.sleep(interval)
        except KeyboardInterrupt:
            pass
        finally:
            sig.stop()
            log(f"退出 {json.dumps(self.arbiter.snapshot(), ensure_ascii=False)}")
        return 0


def main() -> int:
    p = argparse.ArgumentParser(description="刘看山桌宠 · 大脑进程")
    p.add_argument("--preset", default="normal", help="config.json 里的预设，路演用 demo")
    p.add_argument("--offline", action="store_true",
                   help="离线演示：只用缓存回答，一次接口都不调")
    p.add_argument("--selftest", action="store_true", help="不启动采集，只验证装配")
    p.add_argument("--ingest-port", type=int, default=8765,
                   help="知乎扩展上报阅读进度的本地端口，0 表示关闭")
    args = p.parse_args()

    if args.selftest:
        d = Daemon(args)
        assert d.engine and d.arbiter
        anims = sorted(p.stem for p in (HERE / "assets" / "anim").glob("*.gif"))
        missing = [v for v in set(ANIM_FOR_RULE.values()) | {ANIM_DEFAULT, ANIM_GREET, ANIM_PLAY}
                   if v not in anims]
        print(f"  素材动画 : {anims}")
        print(f"  规则映射 : {ANIM_FOR_RULE}")
        print(f"  缺失素材 : {missing or '无'}")
        print(f"  zhihu-cli: {find_cli() or '未找到'}")
        print(f"  额度快照 : {json.dumps(d.quota.describe(), ensure_ascii=False)}")
        print(f"\n装配自检：{'PASS' if not missing else 'FAIL'}")
        return 0 if not missing else 1

    return Daemon(args).run()


if __name__ == "__main__":
    sys.exit(main())
