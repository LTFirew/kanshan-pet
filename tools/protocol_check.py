# -*- coding: utf-8 -*-
"""
协议联调：不开 Electron，直接用 stdin/stdout 驱动 pet_daemon，
验证「主动弹出 -> 点击 -> 预填提问 -> 流式回答」这条链路真的通。

离线模式运行，一次接口都不调。
"""
import json, pathlib, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parent.parent
CACHE = ROOT / "answer_cache.json"

# 预置一条缓存，模拟路演离线回放
demo_q = "《知乎黑客松 S3》这篇文章的核心观点是什么"
cache = {}
if CACHE.is_file():
    cache = json.loads(CACHE.read_text(encoding="utf-8"))
cache[f"answer|{demo_q}"] = "这篇讲的是用 AI 做陪伴型交互：先观察时机，再开口。"
CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")

p = subprocess.Popen(
    [sys.executable, str(ROOT / "pet_daemon.py"), "--preset", "demo", "--offline"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8", bufsize=1, cwd=str(ROOT),
)

events, deadline = [], time.time() + 30
sent_demo = sent_click = sent_chip = False
stream = []

def send(obj):
    p.stdin.write(json.dumps(obj) + "\n")
    p.stdin.flush()

while time.time() < deadline:
    line = p.stdout.readline()
    if not line:
        break
    line = line.strip()
    if not line.startswith("{"):
        continue
    msg = json.loads(line)
    ev = msg.get("ev")
    events.append(ev)

    if ev == "ready":
        print(f"[ready] 动画={msg['anims']} 钩子={msg['hook']} 离线={msg['offline']}")
        if not sent_demo:
            sent_demo = True
            send({"cmd": "demo", "rule": "finished_reading"})
    elif ev == "bubble":
        chips = [(c["label"], c["tier"], c["enabled"], c["reason"]) for c in msg["chips"]]
        print(f"[bubble] source={msg['source']} rule={msg['rule']}")
        print(f"         text={msg['text']!r}")
        print(f"         chips={chips}")
        if msg["source"] == "proactive" and not sent_click:
            sent_click = True
            send({"cmd": "click"})
        elif msg["source"] == "user" and not sent_chip:
            sent_chip = True
            target = next((c for c in msg["chips"] if c["enabled"]), None)
            print(f"[click ] 选芯片 -> {target['label'] if target else None}")
            if target:
                send({"cmd": "chip", "id": target["id"]})
            else:
                break
    elif ev == "stream_begin":
        print(f"[stream] 开始 tier={msg['tier']} query={msg['query']!r}")
    elif ev == "stream":
        stream.append(msg["delta"])
    elif ev == "stream_end":
        print(f"[stream] 收到 {len(''.join(stream))} 字：{''.join(stream)[:60]}")
        send({"cmd": "quit"})
        break

p.terminate()
err = p.stderr.read()[:400]

ok = all(e in events for e in ("ready", "bubble", "stream_begin", "stream", "stream_end")) \
     and sent_click and sent_chip and "".join(stream)
print(f"\n事件序列: {events}")
if err.strip():
    print(f"stderr:\n{err}")
print("协议联调:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
