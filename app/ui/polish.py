"""
polish.py — 把动效"铺"到整个界面上
------------------------------------------------
motion.py 提供能力，这里负责**接线**：一个个手工接太慢也太容易漏，
所以走"遍历控件树 + 统一挂动效"的路子。

两类动效：

1. **悬停过渡（HoverGlow）**：CTk 的按钮/卡片默认是"瞬间跳色"，
   这里把 `hover_color` 中和成正常色，再由补间去渐变 —— 鼠标扫过去是
   "亮起来"而不是"啪一下"。
2. **入场淡入（cascade）**：Tk 控件没有透明度，所以"淡入"用
   **颜色渐显**实现：先压暗到接近底色，再渐变回原色；配合错开的延迟，
   面板会一层层浮出来。改的是 `fg_color`，不动任何几何 → 不会破坏布局。

全部实现都在 try/except 里：动效永远不能让界面出错。
"""

from __future__ import annotations

import sys

from ..theme import Anim
from . import motion

# 参与悬停渐变的控件类型名（CTk 的类名）
_HOVER_TYPES = ("CTkButton", "CTkSegmentedButton", "CTkOptionMenu",
                "CTkComboBox", "CTkSwitch", "CTkCheckBox")

_SKIP_FG = ("transparent", None, "")


def _fg_of(widget):
    """取控件当前底色（CTk 可能是 (light, dark) 元组，取后一个）。"""
    try:
        fg = widget.cget("fg_color")
    except Exception:  # noqa: BLE001
        return None
    if isinstance(fg, (list, tuple)):
        fg = fg[-1] if fg else None
    return fg


def _is_real_gui() -> bool:
    return motion.is_enabled()


def polish_buttons(root, *, lift: float = 0.10, depth: int = 0) -> int:
    """
    递归给树里的按钮/开关挂悬停渐变。返回接线的控件数。

    `lift` 是悬停时相对当前底色的提亮量。
    """
    if not _is_real_gui():
        return 0
    count = 0
    try:
        children = list(root.winfo_children())
    except Exception:  # noqa: BLE001
        return 0
    for w in children:
        name = type(w).__name__
        if name in _HOVER_TYPES:
            try:
                normal = _fg_of(w)
                if normal in _SKIP_FG:
                    raise ValueError("没有底色")
                hover = motion.lighten(normal, lift)
                # 中和 CTk 自带的瞬间跳色，把过渡交给补间
                w.configure(hover_color=normal)
                motion.HoverGlow(w, ["fg_color"],
                                 {"fg_color": normal},
                                 {"fg_color": hover},
                                 duration=Anim.HOVER_MS)
                count += 1
            except Exception:  # noqa: BLE001, S110
                pass
        count += polish_buttons(w, lift=lift, depth=depth + 1)
    return count


def cascade(widgets, *, duration: int = Anim.SWITCH_MS, step: int = 55,
            amount: float = 0.55) -> int:
    """
    依次"颜色淡入"：每个控件先被压暗/压向底色，再渐变回原色。

    `widgets` 顺序即播放顺序；`step` 是相邻控件的启动间隔（毫秒）。
    """
    if not _is_real_gui():
        return 0
    n = 0
    for i, w in enumerate(widgets):
        if w is None:
            continue
        original = _fg_of(w)
        if original in _SKIP_FG:
            continue
        start = motion.mix(original, "#000000", amount * 0.35)
        try:
            w.configure(fg_color=start)
        except Exception:  # noqa: BLE001, S112
            continue
        _schedule(w, i * step, original, start, duration)
        n += 1
    return n


def _schedule(widget, delay: int, original: str, start: str,
              duration: int) -> None:
    def _run():
        motion.animate(
            widget, duration,
            lambda t: _set_fg(widget, motion.lerp_color(start, original, t)))

    try:
        widget.after(max(0, int(delay)), _run)
    except Exception:  # noqa: BLE001, S110
        pass


def _set_fg(widget, color: str) -> None:
    try:
        widget.configure(fg_color=color)
    except Exception:  # noqa: BLE001, S110
        pass


def _by_name(root, name: str):
    try:
        for w in root.winfo_children():
            if type(w).__name__ == name:
                return w
    except Exception:  # noqa: BLE001
        return None
    return None


def install(app, *, stagger: bool = True) -> dict:
    """
    主窗口显示后调用一次：给整个界面挂上动效。

    返回统计（便于自测/日志）：{"hover": n, "fade": n}
    """
    stats = {"hover": 0, "fade": 0}
    if not _is_real_gui():
        return stats
    try:
        stats["hover"] = polish_buttons(app)
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        groups = collect_fade_targets(app, limit=18)
        stats["fade"] = cascade(groups, step=55 if stagger else 0)
    except Exception:  # noqa: BLE001, S110
        pass
    return stats


def collect_fade_targets(root, limit: int = 18) -> list:
    """
    广度优先挑出"有实色底的面板"（玻璃卡片就是这些）作为淡入目标。

    背景层是透明的（为了露出渐变底），跳过它们。
    """
    out, queue = [], [root]
    while queue and len(out) < limit:
        w = queue.pop(0)
        try:
            kids = list(w.winfo_children())
        except Exception:  # noqa: BLE001
            kids = []
        queue.extend(kids)
        if w is root:
            continue
        if type(w).__name__ not in ("CTkFrame", "CTkScrollableFrame",
                                    "CTkTabview"):
            continue
        if _fg_of(w) in _SKIP_FG:
            continue
        try:
            if w.winfo_width() < 60 or w.winfo_height() < 24:
                continue
        except Exception:  # noqa: BLE001, S110
            pass
        out.append(w)
    return out


def report() -> str:
    return f"polish 已加载（Python {sys.version_info.major}.{sys.version_info.minor}）"


# ----------------------------------------------------------------------
# 「伸出」入场：侧边栏选项换模式时一条条滑进来
# ----------------------------------------------------------------------
def reveal(widgets, *, step: int = 45, shift: int = 16,
           duration: int = 240, amount: float = 0.5) -> int:
    """
    让一组控件"从左边滑出来"：错开时间 + 颜色渐显 + 左边距从 -shift 收回。

    用 grid 的 padx 左值做位移（不动 pack/grid 归属，不会破坏布局），
    所以对 grid 管理的侧边栏项目都安全；拿不到 grid 信息就只做颜色淡入。
    """
    if not _is_real_gui():
        return 0
    n = 0
    for i, w in enumerate(widgets):
        if w is None:
            continue
        try:
            original = _fg_of(w)
        except Exception:  # noqa: BLE001, S112
            continue
        delay = i * step
        _reveal_one(w, delay, shift, duration, amount, original)
        n += 1
    return n


def _reveal_one(widget, delay: int, shift: int, duration: int,
                amount: float, original) -> None:
    def _run():
        # 1) 位移：grid 的左 padx 从 -shift 收回原位
        base_pad = None
        try:
            info = widget.grid_info()
            pad = info.get("padx")
            if isinstance(pad, (list, tuple)):
                base_pad = (int(pad[0]), int(pad[1]) if len(pad) > 1 else 0)
            elif pad is not None:
                base_pad = (round(pad), round(pad))
        except Exception:  # noqa: BLE001, S110
            pass

        if base_pad is not None:
            left, right = base_pad

            def _frame(t: float):
                try:
                    widget.grid_configure(
                        padx=(round(motion.lerp(left - shift, left, t)),
                              right))
                except Exception:  # noqa: BLE001, S110
                    pass

            motion.animate(widget, duration, _frame)

        # 2) 颜色渐显（Tk 没有透明度，用压暗再回原色近似）
        if original not in _SKIP_FG:
            start = motion.mix(original, "#000000", amount * 0.5)
            try:
                widget.configure(fg_color=start)
            except Exception:  # noqa: BLE001
                return
            motion.animate(
                widget, duration,
                lambda t: _set_fg(
                    widget, motion.lerp_color(start, original, t)))

    try:
        widget.after(max(0, int(delay)), _run)
    except Exception:  # noqa: BLE001, S110
        pass


def sidebar_options(sidebar) -> list:
    """侧边栏里"随模式变化"的那些块（用于换模式时的伸出动画）。"""
    out = []
    try:
        for w in sidebar.winfo_children():
            name = type(w).__name__
            if name not in ("CTkFrame", "CTkScrollableFrame"):
                continue
            try:
                if w.winfo_manager() != "grid":
                    continue
                if not w.winfo_ismapped():
                    continue
            except Exception:  # noqa: BLE001, S112
                continue
            out.append(w)
    except Exception:  # noqa: BLE001, S110
        pass
    return out
