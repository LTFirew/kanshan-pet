# -*- coding: utf-8 -*-
"""实测直答流式输出的首字延迟与总耗时。只调用一次，用完即删。"""
import os, subprocess, sys, time

CLI = r"C:\Users\ltfirew\.box-agent-kanshan\cli\zhihu\current\zhihu-cli.exe"
env = dict(os.environ)
env.pop("ZHIHU_ACCESS_SECRET", None)          # 本会话约定：屏蔽环境变量，用密钥链里的新密钥

t0 = time.monotonic()
p = subprocess.Popen(
    [CLI, "answer", "--query", "一句话说明桌宠该在什么时候主动说话",
     "--stream", "--output", "text"],
    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    bufsize=0,
)
first = None
chunks, total = 0, 0
while True:
    b = p.stdout.read(1)
    if not b:
        break
    if first is None:
        first = time.monotonic() - t0
    total += len(b)
    chunks += 1
p.wait()
elapsed = time.monotonic() - t0
err = p.stderr.read().decode("utf-8", "replace").strip()

print(f"退出码      : {p.returncode}")
print(f"首字节延迟  : {first:.2f}s" if first else "首字节延迟  : 无输出")
print(f"总耗时      : {elapsed:.2f}s")
print(f"输出字节    : {total}")
if err:
    print(f"stderr      : {err[:300]}")
