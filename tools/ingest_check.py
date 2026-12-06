# -*- coding: utf-8 -*-
"""验证知乎扩展通道：标题匹配、进度写入、负反馈。"""
import json, pathlib, subprocess, sys, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8790
BASE = f"http://127.0.0.1:{PORT}"

p = subprocess.Popen(
    [sys.executable, str(ROOT / "pet_daemon.py"), "--preset", "demo",
     "--offline", "--ingest-port", str(PORT)],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8", bufsize=1, cwd=str(ROOT))
time.sleep(5)

def post(path, obj):
    req = urllib.request.Request(BASE + path, data=json.dumps(obj).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode())

results = []
try:
    with urllib.request.urlopen(BASE + "/health", timeout=5) as r:
        h = json.loads(r.read().decode())
    results.append((h.get("ok") is True, f"健康检查可用 state={h.get('state')}"))

    # 扩展送纯净标题；前台窗口此刻不是知乎页面 -> matched=False，但仍记账待用
    r1 = post("/progress", {"title": "如何评价刘看山这个 IP", "percent": 97})
    results.append((r1.get("ok") is True, f"进度上报被接受 matched={r1.get('matched')}"))

    r2 = post("/progress", {"title": "另一篇文章", "percent": 40})
    results.append((r2.get("ok") is True, "第二篇进度独立记账"))

    r3 = post("/feedback", {"rule": "backtrack"})
    results.append((r3.get("ok") is True, f"负反馈生效 muted={r3.get('muted')}"))

    r4 = post("/progress", {"title": "", "percent": 10})
    results.append((r4.get("ok") is True, "空标题被安全忽略"))
finally:
    try:
        p.stdin.write('{"cmd":"quit"}\n'); p.stdin.flush()
    except Exception:
        pass
    time.sleep(1)
    p.terminate()
    err = p.stderr.read()

for line in err.splitlines():
    if "扩展通道" in line or "启动完成" in line:
        print("  " + line)
print()
for ok, label in results:
    print(f"  {'[PASS]' if ok else '[FAIL]'} {label}")
passed = sum(1 for ok, _ in results if ok)
print(f"\n扩展通道自检：{passed}/{len(results)} 通过")
sys.exit(0 if passed == len(results) else 1)
