# -*- coding: utf-8 -*-
"""
从素材 GIF 的真实 alpha 预计算命中掩码。

桌宠窗口是透明无边框的，默认必须让鼠标穿透，否则会挡住用户正常点击。
但「刘看山身体」这块又要能点。Electron 的 setIgnoreMouseEvents 只能整窗开关，
所以渲染层需要知道哪些像素是不透明的 —— 这份掩码就是答案。

做法：对每个动画取所有帧的 alpha 并集（任一帧不透明即视为可点），
下采样成 GRID×GRID 的位图，导出 JSON 给渲染进程做命中测试。

用并集而不是当前帧：角色在动，若只按当前帧判定，手臂摆动时点击会忽然穿透。
"""

from __future__ import annotations

import json
import pathlib
import sys

from PIL import Image

GRID = 32          # 32x32 对 320px 窗口足够精细（每格 10px），JSON 也小
ALPHA_MIN = 24     # 低于此值当作透明，避开 GIF 边缘的半透明杂点

ROOT = pathlib.Path(__file__).resolve().parent.parent
ANIM = ROOT / "assets" / "anim"
OUT = ROOT / "assets" / "hitmask.json"


def union_mask(path: pathlib.Path) -> tuple[list[list[int]], float]:
    im = Image.open(path)
    w, h = im.size
    cell_w, cell_h = w / GRID, h / GRID
    grid = [[0] * GRID for _ in range(GRID)]

    n = getattr(im, "n_frames", 1)
    for fi in range(n):
        im.seek(fi)
        alpha = im.convert("RGBA").getchannel("A")
        # 缩到网格尺寸，用 MAX 近似「格内任一像素不透明」
        small = alpha.resize((GRID, GRID), Image.BOX)
        px = small.load()
        for y in range(GRID):
            for x in range(GRID):
                if px[x, y] >= ALPHA_MIN:
                    grid[y][x] = 1

    filled = sum(sum(r) for r in grid)
    return grid, filled / (GRID * GRID)


def main() -> int:
    if not ANIM.is_dir():
        print(f"找不到素材目录：{ANIM}", file=sys.stderr)
        return 1

    out = {"grid": GRID, "alpha_min": ALPHA_MIN, "masks": {}}
    for gif in sorted(ANIM.glob("*.gif")):
        grid, ratio = union_mask(gif)
        # 压成每行一个十六进制串，比嵌套数组小一半且仍可读
        rows = ["".join(str(v) for v in row) for row in grid]
        out["masks"][gif.stem] = rows
        print(f"{gif.stem:<10} 可点面积 {ratio*100:5.1f}%   帧数 {getattr(Image.open(gif), 'n_frames', 1)}")

    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"\n写入 {OUT.relative_to(ROOT)}  ({OUT.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
