#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
刘看山桌宠 · 气泡仲裁层
========================

把两件事合成同一条链路，而不是两个并行功能：

    静默观察 → 主动弹一句（钩子）→ 用户点一下 → 变成带上下文的提问 → 回答

信号层（pet_signals.py）判断「什么时候值得开口」，本层负责：

  1. 仲裁       —— 主动弹窗和用户交互抢同一个气泡时谁让路
  2. 上下文预填 —— 把「在读哪篇」变成不用打字就能问出的问题
  3. 额度闸门   —— 直答每天只有 2 次，芯片要按剩余额度禁用而不是点下去报错

状态机：

    IDLE ──信号──▶ PROACTIVE ──点击──▶ ENGAGED ──选芯片──▶ ANSWERING
      ▲               │  超时未理             │                  │
      └───────────────┴──────────────────────┴──────────────────┘

核心规则：**用户主动永远优先，主动弹窗永不打断用户。**

自检：python interaction.py --selftest
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

# 三层响应。绝大多数点击应该落在 L0，这样额度才够用。
L0 = "L0"   # 本地文案、窗口聚焦，零额度
L1 = "L1"   # 知乎搜索 / 热榜，返回真实来源
L2 = "L2"   # 直答，每天 2 次

# 状态
IDLE = "idle"
PROACTIVE = "proactive"
ENGAGED = "engaged"
ANSWERING = "answering"


@dataclass
class Chip:
    """气泡里的动作芯片。预设选项，点击本身零成本，选哪个才决定是否花额度。"""
    id: str
    label: str
    tier: str
    kind: str                      # local | search | answer | focus | hot
    query: str = ""                # 预填问题模板，{title} 由信号上下文填充
    api: str = ""                  # 对应额度名，用于闸门判断
    enabled: bool = True
    disabled_reason: str = ""


@dataclass
class Bubble:
    source: str                    # proactive（信号触发）| user（点击触发）
    rule: str                      # 触发规则；用户主动点击时为 manual
    text: str
    chips: List[Chip]
    context: Dict[str, str]
    born: float


@dataclass
class Action:
    """交给执行层的指令。执行层照着 kind 去 spawn CLI 或切窗口。"""
    chip_id: str
    tier: str
    kind: str
    query: str
    api: str = ""
    rule: str = ""


# ----------------------------------------------------------------------
# 芯片编排：四条信号 → 四种不同的预填问题
# 这就是「静默弹出」和「主动交互」真正的接合点
# ----------------------------------------------------------------------

CHIP_PLAN: Dict[str, List[Chip]] = {
    "finished_reading": [
        Chip("related", "找找相关的", L1, "search", "{title}", "zhihu_search"),
        Chip("ask_core", "问看山这篇讲了啥", L2, "answer",
             "《{title}》这篇文章的核心观点是什么", "zhida_openai"),
    ],
    "backtrack": [
        # 用户正卡在某一段，这里的提问对象是明确的
        Chip("explain", "这段讲什么", L2, "answer",
             "用通俗的话解释《{title}》里的核心难点", "zhida_openai"),
        Chip("others", "看看别人怎么说", L1, "search", "{title}", "zhihu_search"),
    ],
    "interrupted": [
        # 零额度的高频交互：直接把原窗口切回前台
        Chip("resume", "回到刚才", L0, "focus"),
        Chip("later", "待会儿再说", L0, "local"),
    ],
    "idle": [
        # 休息提醒不该再去调接口
        Chip("ok", "好", L0, "local"),
        Chip("mute", "安静一会儿", L0, "local"),
    ],
    "manual": [
        # 用户主动点开但没有阅读上下文时
        Chip("hot", "今天知乎在聊什么", L1, "hot", "", "hot_list"),
        Chip("ask_free", "问看山", L2, "answer", "{query}", "zhida_openai"),
        Chip("nothing", "没事", L0, "local"),
    ],
}

PROACTIVE_TEXT = {
    "finished_reading": "太棒啦，又看完一篇《{title}》",
    "backtrack": "需要帮忙吗？",
    "interrupted": "要继续吗？",
    "idle": "需要休息一下吗？",
}


DEFAULT_CFG = {
    "auto_dismiss_s": 8.0,          # 主动气泡没人理就自己收走
    "engaged_timeout_s": 45.0,      # 点开后发呆多久自动收
    "ignore_backoff_after": 3,      # 连续忽略几次开始退让
    "ignore_backoff_mult": 2.0,     # 退让倍数（交给信号层加到 global_min_gap_s）
    "max_backoff_mult": 8.0,
}


# ----------------------------------------------------------------------
# 仲裁器
# ----------------------------------------------------------------------

class Arbiter:
    """
    时钟外部注入，不做 IO，所以整套交互时序可以确定性自检。

    quota_provider() 返回 {api_name: 剩余次数}，由执行层用 `zhihu-cli quota`
    的结果填充并在每次调用后自减；本层只读，不联网。
    """

    def __init__(self, cfg: Optional[dict] = None,
                 quota_provider: Optional[Callable[[], Dict[str, int]]] = None):
        self.cfg = dict(DEFAULT_CFG, **(cfg or {}))
        self.quota_provider = quota_provider or (lambda: {})
        self.state: str = IDLE
        self.bubble: Optional[Bubble] = None
        self.last_touch: float = 0.0

        # 统计，用于退让和路演复盘
        self.ignored_streak: int = 0
        self.backoff_mult: float = 1.0
        self.suppressed: int = 0        # 被用户交互挡掉的主动弹窗次数
        self.shown: int = 0
        self.actions: List[Action] = []

        # 演示锁：手动触发的场景在这段时间内不被自然信号顶掉。
        # 实测踩过这个坑 —— 演示「中断」时真实的空闲信号把气泡覆盖了。
        self.pin_until: float = -1e9

    # ---------- 额度闸门 ----------

    def _gate(self, chips: List[Chip], context: Dict[str, str]) -> List[Chip]:
        """按剩余额度和上下文完整度决定芯片可用性，禁用而不是让用户点了才报错。"""
        quota = self.quota_provider() or {}
        out: List[Chip] = []
        for c in chips:
            chip = Chip(**{**c.__dict__})
            if chip.api:
                left = quota.get(chip.api)
                if left is not None and left <= 0:
                    chip.enabled = False
                    chip.disabled_reason = (
                        "今天的直答次数用完了，明天再聊"
                        if chip.api == "zhida_openai" else "今天这项额度用完了"
                    )
            # 需要标题却没拿到标题的芯片直接不给
            if chip.enabled and "{title}" in chip.query and not context.get("title"):
                chip.enabled = False
                chip.disabled_reason = "没认出在读哪篇"
            out.append(chip)
        return out

    # ---------- 主动：信号驱动 ----------

    def pin(self, now: float, seconds: float = 12.0) -> None:
        """锁住当前气泡，期间自然信号不得覆盖。手动演示时使用。"""
        self.pin_until = now + float(seconds)

    def on_signal(self, rule: str, context: Dict[str, str], now: float,
                  pinned: bool = False) -> Optional[Bubble]:
        """
        信号层给出一条可以开口的时机。

        用户正在交互（ENGAGED / ANSWERING）时直接丢弃，不排队：
        等用户看完回答再冒出一句三十秒前的话，比不说更糟。
        """
        if self.state in (ENGAGED, ANSWERING):
            self.suppressed += 1
            return None
        # 演示锁期内，只有演示自己能换气泡
        if not pinned and now < self.pin_until:
            self.suppressed += 1
            return None
        if self.state == PROACTIVE:
            # 上一条还没人理，让新的覆盖它，但忽略计数照算
            self.ignored_streak += 1
            self._apply_backoff()

        title = context.get("title", "")
        text = PROACTIVE_TEXT.get(rule, "").format(title=title)
        bubble = Bubble(
            source="proactive", rule=rule, text=text,
            chips=self._gate(CHIP_PLAN.get(rule, []), context),
            context=dict(context), born=now,
        )
        self.bubble = bubble
        self.state = PROACTIVE
        self.last_touch = now
        self.shown += 1
        return bubble

    # ---------- 被动：用户驱动 ----------

    def on_click(self, now: float, context: Optional[Dict[str, str]] = None) -> Bubble:
        """
        用户点刘看山。任何状态都响应，不受冷却和静默时段限制 —— 这是用户自己发起的。

        若此刻正挂着主动气泡，则原地升级为会话并**保留原有上下文**：
        用户点的就是那句话，问题对象不能丢。这是两种模式真正接上的地方。
        """
        self.ignored_streak = 0
        self.backoff_mult = 1.0

        if self.state == PROACTIVE and self.bubble:
            b = self.bubble
            b.source = "user"
            b.chips = self._gate(CHIP_PLAN.get(b.rule, []), b.context)
            self.state = ENGAGED
            self.last_touch = now
            return b

        ctx = dict(context or {})
        bubble = Bubble(
            source="user", rule="manual",
            text="在呢，想问什么？",
            chips=self._gate(CHIP_PLAN["manual"], ctx),
            context=ctx, born=now,
        )
        self.bubble = bubble
        self.state = ENGAGED
        self.last_touch = now
        return bubble

    def on_chip(self, chip_id: str, now: float,
                free_text: str = "") -> Optional[Action]:
        """用户选了一个芯片。返回执行层该做什么；被禁用或状态不符时返回 None。"""
        if self.state not in (ENGAGED, PROACTIVE) or not self.bubble:
            return None
        chip = next((c for c in self.bubble.chips if c.id == chip_id), None)
        if chip is None or not chip.enabled:
            return None

        query = chip.query.format(
            title=self.bubble.context.get("title", ""),
            query=free_text or self.bubble.context.get("title", ""),
        ).strip()

        action = Action(chip_id=chip.id, tier=chip.tier, kind=chip.kind,
                        query=query, api=chip.api, rule=self.bubble.rule)
        self.actions.append(action)
        self.last_touch = now

        if chip.kind in ("answer", "search", "hot"):
            self.state = ANSWERING
        else:
            self._reset(now)
        return action

    def on_answer_done(self, now: float) -> None:
        self._reset(now)

    def on_dismiss(self, now: float, by_user: bool = True) -> None:
        if not by_user and self.state == PROACTIVE:
            self.ignored_streak += 1
            self._apply_backoff()
        self._reset(now)

    def tick(self, now: float) -> Optional[str]:
        """主循环每拍调一次，处理自动收起。返回收起原因。"""
        if self.state == PROACTIVE:
            if now - self.last_touch >= float(self.cfg["auto_dismiss_s"]):
                self.on_dismiss(now, by_user=False)
                return "proactive_timeout"
        elif self.state == ENGAGED:
            if now - self.last_touch >= float(self.cfg["engaged_timeout_s"]):
                self._reset(now)
                return "engaged_timeout"
        return None

    # ---------- 内部 ----------

    def _apply_backoff(self) -> None:
        """连续被忽略就主动退让。和「点不准」不同：这是软信号，只拉长间隔。"""
        if self.ignored_streak >= int(self.cfg["ignore_backoff_after"]):
            self.backoff_mult = min(
                float(self.cfg["max_backoff_mult"]),
                self.backoff_mult * float(self.cfg["ignore_backoff_mult"]),
            )

    def _reset(self, now: float) -> None:
        self.state = IDLE
        self.bubble = None
        self.last_touch = now

    def gap_multiplier(self) -> float:
        """交给信号层乘到 global_min_gap_s 上。"""
        return self.backoff_mult

    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "rule": self.bubble.rule if self.bubble else None,
            "主动弹出": self.shown,
            "被用户交互挡掉": self.suppressed,
            "连续忽略": self.ignored_streak,
            "间隔倍数": self.backoff_mult,
        }


# ----------------------------------------------------------------------
# 自检
# ----------------------------------------------------------------------

ARTICLE_CTX = {"title": "如何评价刘看山这个 IP", "process": "chrome.exe"}
FULL_QUOTA = {"zhida_openai": 2, "zhihu_search": 10, "hot_list": 2}
NO_ZHIDA = {"zhida_openai": 0, "zhihu_search": 10, "hot_list": 2}


def selftest() -> int:
    results: List[tuple] = []

    def check(cond, label):
        results.append((bool(cond), label))

    # --- 合流：主动弹窗被点击后升级为会话，上下文保留 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    b = a.on_signal("finished_reading", ARTICLE_CTX, now=1.0)
    check(b and "刘看山" in b.text and a.state == PROACTIVE,
          "主动：读完一篇后弹出带标题的祝贺")
    b2 = a.on_click(now=2.0)
    check(a.state == ENGAGED and b2.rule == "finished_reading"
          and b2.context["title"] == ARTICLE_CTX["title"],
          "合流：点击把主动气泡升级为会话，且保留原文上下文")
    act = a.on_chip("ask_core", now=3.0)
    check(act and act.kind == "answer" and ARTICLE_CTX["title"] in act.query,
          "合流：预填问题带上文章标题，用户不用打字")

    # --- 互不打断：回答进行中丢弃新信号 ---
    check(a.state == ANSWERING, "交互：选了直答芯片后进入回答态")
    check(a.on_signal("idle", {}, now=4.0) is None and a.suppressed == 1,
          "仲裁：回答进行中的主动信号被丢弃，不排队")
    a.on_answer_done(now=10.0)
    check(a.state == IDLE, "交互：回答结束回到空闲")

    # --- 用户优先：会话期间不被主动信号覆盖 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    a.on_click(now=1.0, context=ARTICLE_CTX)
    check(a.state == ENGAGED and a.bubble.rule == "manual",
          "主动交互：无信号时点击给出通用芯片")
    check(a.on_signal("backtrack", ARTICLE_CTX, now=2.0) is None,
          "仲裁：用户已点开气泡时，主动弹窗让路")

    # --- 额度闸门 ---
    a = Arbiter(quota_provider=lambda: NO_ZHIDA)
    b = a.on_signal("backtrack", ARTICLE_CTX, now=1.0)
    ask = next(c for c in b.chips if c.id == "explain")
    other = next(c for c in b.chips if c.id == "others")
    check(not ask.enabled and "用完" in ask.disabled_reason,
          "额度：直答归零时芯片禁用并给出人话提示")
    check(other.enabled, "额度：直答归零不影响知乎搜索芯片")
    a.on_click(now=2.0)
    check(a.on_chip("explain", now=3.0) is None,
          "额度：被禁用的芯片点下去不产生任何调用")
    act = a.on_chip("others", now=4.0)
    check(act and act.kind == "search" and act.api == "zhihu_search",
          "额度：降级到知乎搜索仍可用，返回真实来源")

    # --- 上下文缺失时不给需要标题的芯片 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    b = a.on_signal("finished_reading", {"title": ""}, now=1.0)
    check(all(not c.enabled for c in b.chips if "{title}" in c.query),
          "闸门：没认出文章标题时，依赖标题的芯片不可点")

    # --- 零额度交互：中断场景直接切回窗口 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    a.on_signal("interrupted", ARTICLE_CTX, now=1.0)
    a.on_click(now=2.0)
    act = a.on_chip("resume", now=3.0)
    check(act and act.tier == L0 and act.kind == "focus" and not act.api,
          "零额度：回到刚才只切窗口，不碰接口")
    check(a.state == IDLE, "零额度：本地动作执行完直接收起气泡")

    # --- 空闲提醒不该再调接口 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    b = a.on_signal("idle", {}, now=1.0)
    check(all(c.tier == L0 for c in b.chips), "空闲：休息提醒只给本地芯片")

    # --- 忽略退让 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    t = 0.0
    for _ in range(3):
        t += 1.0
        a.on_signal("backtrack", ARTICLE_CTX, now=t)
        t += 9.0
        a.tick(now=t)                      # 超过 auto_dismiss_s，自动收起
    check(a.ignored_streak == 3 and a.gap_multiplier() > 1.0,
          "退让：连续三次没人理，主动间隔自动拉长")
    a.on_click(now=t + 1.0)
    check(a.ignored_streak == 0 and a.gap_multiplier() == 1.0,
          "退让：用户一旦主动点击，退让立即清零")

    # --- 自动收起 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    a.on_signal("backtrack", ARTICLE_CTX, now=1.0)
    check(a.tick(now=5.0) is None, "收起：未到时限不收气泡")
    check(a.tick(now=12.0) == "proactive_timeout" and a.state == IDLE,
          "收起：主动气泡超时自动消失")
    a.on_click(now=20.0, context=ARTICLE_CTX)
    check(a.tick(now=30.0) is None and a.state == ENGAGED,
          "收起：用户会话的容忍时间比主动气泡长")
    check(a.tick(now=70.0) == "engaged_timeout", "收起：会话发呆过久也会收起")

    # --- 演示锁：手动演示不被自然信号顶掉 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    b = a.on_signal("interrupted", ARTICLE_CTX, now=1.0, pinned=True)
    a.pin(now=1.0, seconds=15.0)
    check(b and b.rule == "interrupted", "演示锁：手动触发中断场景正常弹出")
    check(a.on_signal("idle", {}, now=3.0) is None and a.bubble.rule == "interrupted",
          "演示锁：锁定期内真实空闲信号无法覆盖演示气泡")
    check(a.on_signal("idle", {}, now=20.0) is not None,
          "演示锁：锁过期后恢复正常响应")

    # --- 自由提问走 manual 芯片 ---
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    a.on_click(now=1.0, context={})
    act = a.on_chip("ask_free", now=2.0, free_text="桌宠该怎么设计才不烦人")
    check(act and act.query == "桌宠该怎么设计才不烦人",
          "主动交互：自由提问把用户输入带给直答")

    passed = sum(1 for ok, _ in results if ok)
    for ok, label in results:
        print(f"  {'[PASS]' if ok else '[FAIL]'} {label}")
    print(f"\n交互仲裁自检：{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


def demo() -> int:
    """打一遍典型时序，确认两种模式在同一条链路上。"""
    a = Arbiter(quota_provider=lambda: FULL_QUOTA)
    print("场景：用户读完一篇 → 看山主动开口 → 用户点开追问 → 中途来了空闲信号\n")
    b = a.on_signal("finished_reading", ARTICLE_CTX, now=1.0)
    print(f"[主动] {b.text}")
    print(f"       芯片 {[(c.label, c.tier) for c in b.chips]}")
    b = a.on_click(now=3.0)
    print(f"[点击] 升级为会话，上下文仍是《{b.context['title']}》")
    act = a.on_chip("ask_core", now=4.0)
    print(f"[执行] {act.tier} {act.kind}  query={act.query}")
    print(f"[仲裁] 回答中来了空闲信号 -> {a.on_signal('idle', {}, now=5.0)}")
    a.on_answer_done(now=12.0)
    print(f"[状态] {json.dumps(a.snapshot(), ensure_ascii=False)}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="刘看山桌宠 · 气泡仲裁层")
    p.add_argument("--selftest", action="store_true", help="验证仲裁、合流、额度闸门与退让")
    p.add_argument("--demo", action="store_true", help="打印一遍典型交互时序")
    args = p.parse_args()
    if args.demo:
        return demo()
    return selftest()


if __name__ == "__main__":
    sys.exit(main())
