# -*- coding: utf-8 -*-
"""端到端验证：真实前台窗口 -> ingest 注入阅读进度 -> 事件输出。验证后即删。"""
import json, os, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pet_signals as ps

win = ps.Win32Signals().foreground_window()
print(f"当前前台窗口：[{win.process}] {win.title[:50]}")

cfg = ps.load_config(os.path.join(HERE, "config.json"), "demo")
cfg["reading_processes"] = list(cfg["reading_processes"]) + [win.process]
cfg["rules"]["finished_reading"]["settle_s"] = 1.0
cfg["rules"]["idle"]["idle_s"] = 9999          # 隔离，只验证 finished_reading
tmp_cfg = os.path.join(HERE, "_e2e_cfg.json")
tmp_events = os.path.join(HERE, "_e2e_events.jsonl")
with open(tmp_cfg, "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, ensure_ascii=False)

dbg_path = os.path.join(HERE, "_e2e_dbg.log")
dbg_fh = open(dbg_path, "w", encoding="utf-8")
proc = subprocess.Popen(
    [sys.executable, os.path.join(HERE, "pet_signals.py"), "--config", tmp_cfg,
     "--json", "--debug", "--duration", "12", "--ingest-port", "8766", "--events", tmp_events],
    stdout=subprocess.PIPE, stderr=dbg_fh, text=True, encoding="utf-8")
time.sleep(2.5)


def post(path, payload):
    req = urllib.request.Request(f"http://127.0.0.1:8766{path}",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


with urllib.request.urlopen("http://127.0.0.1:8766/health", timeout=5) as r:
    print("GET /health ->", r.read().decode("utf-8"))
print("POST /signal ->", post("/signal", {"key": win.key, "title": win.title, "percent": 100}))
time.sleep(3)
print("POST /feedback ->", post("/feedback", {"rule": "backtrack"}))

out, _ = proc.communicate(timeout=25)
lines = [ln for ln in out.splitlines() if ln.strip().startswith("{")]
print(f"\nstdout JSON 事件 {len(lines)} 条：")
for ln in lines:
    print("  ", ln)
on_disk = 0
if os.path.exists(tmp_events):
    with open(tmp_events, encoding="utf-8") as fh:
        on_disk = sum(1 for _ in fh)
print(f"events.jsonl 落盘 {on_disk} 行")

dbg_fh.close()
print("\n前台窗口轨迹（每 2s 一条）：")
with open(dbg_path, encoding="utf-8") as fh:
    for ln in fh:
        if "[dbg]" in ln:
            print("  ", ln.rstrip()[-70:])

ok = any(json.loads(ln)["rule"] == "finished_reading" for ln in lines) and on_disk == len(lines)
for f in (tmp_cfg, tmp_events, dbg_path):
    if os.path.exists(f):
        os.remove(f)
print("\n端到端结论：", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
