"""
motion.py — 统一动画引擎（缓动 / 补间 / 颜色插值）
------------------------------------------------
界面里所有"动"的东西都走这里，避免每个控件自己写 `after` 循环。

设计约束（重要）：
  1. **动画永远不承载逻辑**。任何"动画结束后才能继续"的流程都不允许，
     否则在没有真实 Tk 的环境（测试用的桩）里会永远不推进。
  2. 桩环境 / 关闭动画时，动画直接"跳到终态"（`on_frame(1.0)` 调用一次），
     所以界面代码不用写 `if can_animate` 分支。
  3. 所有补间都在 `widget.after` 上跑，控件销毁时自动作废（不抛异常）。
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from ..theme import Anim

# ----------------------------------------------------------------------
# 开关
# ----------------------------------------------------------------------
_enabled = True


def _real_gui() -> bool:
    """
    判断当前是不是"真的 GUI 环境"。

    测试用的桩会把 customtkinter 换成 types.ModuleType，它没有 __file__；
    真模块有。用这个区分，避免在桩环境里排一堆永远不会执行的回调。
    """
    mod = sys.modules.get("customtkinter")
    return bool(mod) and getattr(mod, "__file__", None) is not None


def set_enabled(flag: bool) -> None:
    """全局开关（首选项「减少动画」/ 无障碍用）。"""
    global _enabled
    _enabled = bool(flag)


def is_enabled() -> bool:
    return _enabled and _real_gui()


# ----------------------------------------------------------------------
# 缓动
# ----------------------------------------------------------------------
def linear(t: float) -> float:
    return t


def ease_out_cubic(t: float) -> float:
    return 1.0 - (1.0 - t) ** 3


def ease_in_out_cubic(t: float) -> float:
    return 4 * t * t * t if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def ease_out_quart(t: float) -> float:
    return 1.0 - (1.0 - t) ** 4


def ease_out_expo(t: float) -> float:
    return 1.0 if t >= 1 else 1 - 2 ** (-10 * t)


def ease_out_back(t: float, overshoot: float = 1.4) -> float:
    c3 = overshoot + 1
    return 1 + c3 * (t - 1) ** 3 + overshoot * (t - 1) ** 2


def ease_in_cubic(t: float) -> float:
    return t * t * t


# ----------------------------------------------------------------------
# 数值 / 颜色
# ----------------------------------------------------------------------
def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _parse(color: str) -> tuple[int, int, int]:
    c = str(color).lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _hex(rgb) -> str:
    r, g, b = (max(0, min(255, round(v))) for v in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"


def lerp_color(a: str, b: str, t: float) -> str:
    """两个 #rrggbb 之间插值（t=0 → a，t=1 → b）。"""
    if not isinstance(a, str) or not a.startswith("#"):
        return b if t >= 1 else a
    if not isinstance(b, str) or not b.startswith("#"):
        return a
    try:
        ra, ga, ba = _parse(a)
        rb, gb, bb = _parse(b)
    except Exception:  # noqa: BLE001
        return b if t >= 1 else a
    return _hex((lerp(ra, rb, t), lerp(ga, gb, t), lerp(ba, bb, t)))


def lighten(color: str, amount: float) -> str:
    """往白色方向提亮（amount 0~1）。"""
    return lerp_color(color, "#FFFFFF", amount)


def darken(color: str, amount: float) -> str:
    return lerp_color(color, "#000000", amount)


def with_alpha_over(color: str, bg: str, alpha: float) -> str:
    """
    "半透明色叠在不透明背景上"的等效实色。

    Tk 的控件不支持 alpha，所以玻璃质感只能这样模拟：把 tint 按 alpha
    混到它底下的背景色上。tint 通常是白或黑。
    """
    return lerp_color(bg, color, alpha)


def mix(a: str, b: str, t: float) -> str:
    return lerp_color(a, b, t)


# ----------------------------------------------------------------------
# 补间
# ----------------------------------------------------------------------
class Tween:
    """一个正在跑的补间。cancel() 之后不再回调。"""

    __slots__ = ("_alive", "_do_cancel", "_id", "_on_done", "_on_frame",
                 "_widget")

    def __init__(self, widget, after_id, on_frame, on_done, do_cancel=None):
        self._widget = widget
        self._id = after_id
        self._alive = True
        self._on_frame = on_frame
        self._on_done = on_done
        self._do_cancel = do_cancel

    @property
    def alive(self) -> bool:
        return self._alive

    def cancel(self) -> None:
        if not self._alive:
            return
        self._alive = False
        if self._do_cancel is not None:
            try:
                self._do_cancel()
            except Exception:  # noqa: BLE001, S110
                pass


def animate(widget, duration: int, on_frame: Callable[[float], None],
            on_done: Callable[[], None] | None = None,
            ease: Callable[[float], float] = ease_out_cubic,
            fps_ms: int = Anim.FRAME_MS) -> Tween | None:
    """
    在 widget 上跑一个 duration 毫秒的补间，每帧回调 on_frame(t)（t 已缓动）。

    非 GUI 环境 / 关闭动画时：直接把终态丢过去（t=1.0）并立刻 on_done，
    这样调用方永远不需要写"环境判断"，也不会出现"动画没跑完流程就卡住"。
    """
    if not is_enabled() or duration <= 0:
        try:
            on_frame(1.0)
        except Exception:  # noqa: BLE001, S110
            pass
        if on_done is not None:
            try:
                on_done()
            except Exception:  # noqa: BLE001, S110
                pass
        return None

    import time
    started = time.perf_counter()
    state = {"alive": True, "id": None}

    def _tick():
        if not state["alive"]:
            return
        try:
            elapsed = (time.perf_counter() - started) * 1000.0
            raw = min(1.0, elapsed / float(duration))
            on_frame(ease(raw))
            if raw >= 1.0:
                state["alive"] = False
                if on_done is not None:
                    on_done()
                return
        except Exception:  # noqa: BLE001
            state["alive"] = False
            return
        try:
            state["id"] = widget.after(fps_ms, _tick)
        except Exception:  # noqa: BLE001
            state["alive"] = False

    def _cancel():
        state["alive"] = False
        try:
            widget.after_cancel(state["id"])
        except Exception:  # noqa: BLE001, S110
            pass

    tw = Tween(widget, None, on_frame, on_done, do_cancel=_cancel)
    try:
        state["id"] = widget.after(0, _tick)
    except Exception:  # noqa: BLE001
        return None
    tw._id = state["id"]
    return tw


def fade_in(widget, duration: int = Anim.SWITCH_MS, on_done=None) -> Tween | None:
    """Tk 控件没有真正的透明度 → 用"从 0 高度/位移"之外最简单的近似：
    窗口用 attributes("-alpha")，普通控件用颜色渐显请用 fade_colors。"""
    if not hasattr(widget, "attributes"):
        return None

    def _frame(t: float):
        try:
            widget.attributes("-alpha", max(0.0, min(1.0, t)))
        except Exception:  # noqa: BLE001, S110
            pass

    return animate(widget, duration, _frame, on_done, ease_out_cubic)


def fade_out(widget, duration: int = Anim.SWITCH_MS, on_done=None
             ) -> Tween | None:
    if not hasattr(widget, "attributes"):
        return None

    def _frame(t: float):
        try:
            widget.attributes("-alpha", max(0.0, 1.0 - t))
        except Exception:  # noqa: BLE001, S110
            pass

    return animate(widget, duration, _frame, on_done, ease_in_out_cubic)


def fade_colors(widget, keys, frm, to, *, duration=Anim.HOVER_MS,
                on_done=None, ease=ease_out_cubic) -> Tween | None:
    """
    把若干颜色属性从 frm 渐变到 to（frm/to 是 {属性名: 颜色}）。

    `keys` 用于只更新存在的属性（CTk 的不同控件可用属性不同）。
    """
    def _frame(t: float):
        patch = {}
        for k in keys:
            if k in frm and k in to:
                patch[k] = lerp_color(frm[k], to[k], t)
        if not patch:
            return
        try:
            widget.configure(**patch)
        except Exception:  # noqa: BLE001, S110
            pass

    return animate(widget, duration, _frame, on_done, ease)


def slide(widget, getter: Callable[[], float], setter: Callable[[float], None],
          target: float, duration: int = Anim.SWITCH_MS,
          ease: Callable[[float], float] = ease_out_cubic,
          on_done=None) -> Tween | None:
    """把某个数值（通常是坐标）从当前值滑到目标值。"""
    try:
        start = float(getter())
    except Exception:  # noqa: BLE001
        start = target

    def _frame(t: float):
        try:
            setter(lerp(start, target, t))
        except Exception:  # noqa: BLE001, S110
            pass

    return animate(widget, duration, _frame, on_done, ease)


def slide_in_dialog(window, x: int, y: int, *, rise: int | None = None,
                    duration: int | None = None, on_done=None):
    """
    弹窗入场：从 (x, y+rise) 滑到 (x, y)，同时 alpha 0 → 1。

    位置由调用方算好（各弹窗自己的居中逻辑），这里只负责"动"。
    两条补间各自独立、都不承载逻辑（动画没跑完也不影响任何流程）。
    """
    rise = Anim.RISE_PX if rise is None else int(rise)
    duration = Anim.DIALOG_MS if duration is None else int(duration)
    try:
        window.attributes("-alpha", 0.0)
    except Exception:  # noqa: BLE001, S110
        pass
    y0 = int(y) + rise

    def _place(v: float):
        try:
            window.geometry(f"+{int(x)}+{int(v)}")
        except Exception:  # noqa: BLE001, S110
            pass

    def _alpha(t: float):
        try:
            window.attributes("-alpha", max(0.0, min(1.0, t)))
        except Exception:  # noqa: BLE001, S110
            pass

    _place(y0)
    slide(window, lambda: y0, _place, float(y), duration=duration)
    return animate(window, duration, _alpha, on_done)


class HoverGlow:
    """
    鼠标悬停时的颜色过渡（按钮 / 卡片 / 行通用）。

    用法：
        HoverGlow(btn, {"fg_color": "#333337"}, {"fg_color": "#3E3E44"},
                  hover={"fg_color": "#44444A"})
    """

    def __init__(self, widget, keys, normal: dict, hover: dict,
                 duration: int = Anim.HOVER_MS):
        self.widget = widget
        self.keys = list(keys)
        self.normal = dict(normal)
        self.hover = dict(hover)
        self.duration = duration
        self._current = dict(normal)
        self._tween = None
        # CTk 控件的鼠标事件落在内部 canvas 上（它的 hover_color 就是这么做的），
        # 只绑外层控件收不到 → 两边都绑
        targets = [widget]
        canvas = getattr(widget, "_canvas", None)
        if canvas is not None:
            targets.append(canvas)
        for target in targets:
            try:
                target.bind("<Enter>", self._on_enter, add="+")
                target.bind("<Leave>", self._on_leave, add="+")
            except Exception:  # noqa: BLE001, S110
                pass

    def _to(self, target: dict):
        if self._tween is not None:
            try:
                self._tween.cancel()
            except Exception:  # noqa: BLE001, S110
                pass
        frm = dict(self._current)
        self._current = dict(target)
        self._tween = fade_colors(self.widget, self.keys, frm, target,
                                  duration=self.duration)

    def _on_enter(self, _e=None):
        self._to(self.hover)

    def _on_leave(self, _e=None):
        self._to(self.normal)


def pulse(widget, keys, base: dict, peak: dict, *, duration=520, rounds=1,
          on_done=None) -> Tween | None:
    """呼吸/脉冲高亮：base → peak → base，重复 rounds 次。"""
    def _apply(frm: dict, to: dict, t: float):
        patch = {}
        for k in keys:
            if k in frm and k in to:
                patch[k] = lerp_color(frm[k], to[k], t)
        if not patch:
            return
        try:
            widget.configure(**patch)
        except Exception:  # noqa: BLE001, S110
            pass

    state = {"n": 0}

    def _cycle():
        def _down():
            state["n"] += 1
            if state["n"] >= rounds:
                if on_done is not None:
                    try:
                        on_done()
                    except Exception:  # noqa: BLE001, S110
                        pass
                return
            _cycle()

        return animate(widget, duration // 2,
                       lambda t: _apply(base, peak, t), _down,
                       ease_in_out_cubic)

    return _cycle()


