"""
tooltip.py — 窗内悬停提示（不新开窗口）
------------------------------------------------
用法：
    attach_tooltip(widget, "完整路径…")
    attach_tooltip(widget, lambda: 动态文本())
    attach_tooltip(widget, "说明", delay=250, wraplength=380)

实现：提示卡片是**主窗口内的一个悬浮 CTkFrame**（`place` 贴到控件附近），
不是 `CTkToplevel` —— 和 overlay.py 的窗内弹窗同一路线，不会冒出独立窗口。

  · 默认贴在控件下方；下方装不下就翻到上方；右侧超界就往左让
  · 出现时轻微上浮 + 底色渐显（走 motion 缓动，动画不承载逻辑）
  · 离开 / 点击 / 宿主窗口尺寸变化 → 消失
  · 所有异常都被吞掉 —— 提示失败绝不能影响主流程
"""

from collections.abc import Callable

import customtkinter as ctk

from ...theme import Anim, Color, Font
from .. import motion

_MAX_CHARS = 400
_GAP = 8        # 与控件之间的间距
_EDGE = 6       # 与宿主窗口边缘的安全距离
_RISE = 6       # 出现时的上浮距离


class Tooltip:
    """窗内提示卡片。构造即挂上事件；失败时不抛异常。"""

    def __init__(self, widget, text: str | Callable[[], str], *,
                 delay: int = 0, wraplength: int | None = None):
        self.widget = widget
        self._text = text
        self._delay = max(0, int(delay))
        self._wraplength = wraplength
        self._box = None
        self._after_id = None
        self._host_geom = None
        try:
            widget.bind("<Enter>", self._on_enter, add="+")
            widget.bind("<Leave>", self._hide, add="+")
            widget.bind("<ButtonPress>", self._hide, add="+")
            host = widget.winfo_toplevel()
            if host is not None:
                host.bind("<Configure>", self._on_host_configure, add="+")
        except Exception:  # noqa: BLE001, S110
            pass

    # ------------------------------------------------------------------
    def _resolve_text(self) -> str:
        try:
            text = self._text() if callable(self._text) else self._text
        except Exception:  # noqa: BLE001
            return ""
        text = str(text or "")
        if len(text) > _MAX_CHARS:
            text = text[:_MAX_CHARS] + "…"
        return text

    def _on_enter(self, _event=None):
        if self._delay:
            self._cancel_after()
            try:
                self._after_id = self.widget.after(self._delay, self._show)
            except Exception:  # noqa: BLE001
                self._show()
        else:
            self._show()

    def _on_host_configure(self, _event=None):
        """窗口动了 → 收掉提示（几何没变就不动，避免 Configure 回环）。"""
        if self._box is None:
            return
        try:
            geom = self.widget.winfo_toplevel().winfo_geometry()
        except Exception:  # noqa: BLE001
            geom = None
        if geom is not None and geom == self._host_geom:
            return
        self._hide()

    # ------------------------------------------------------------------
    def _show(self):
        self._after_id = None
        if self._box is not None:
            return
        text = self._resolve_text()
        if not text:
            return
        try:
            host = self.widget.winfo_toplevel()
        except Exception:  # noqa: BLE001
            return
        if host is None:
            return

        try:
            host.update_idletasks()
            host_w = int(host.winfo_width())
            host_h = int(host.winfo_height())
        except Exception:  # noqa: BLE001
            return
        if host_w <= 1 or host_h <= 1:
            return

        try:
            box = ctk.CTkFrame(host, fg_color=Color.LOG_BG,
                               corner_radius=6, border_width=1,
                               border_color=Color.BORDER)
            wrap = self._wraplength or max(200, min(520, host_w - 80))
            ctk.CTkLabel(box, text=text, font=Font.SMALL,
                         text_color=Color.TEXT_PRIMARY,
                         fg_color=Color.TRANSPARENT, justify="left",
                         anchor="w", wraplength=wrap)\
                .pack(padx=9, pady=5)
            box.place(x=0, y=0)
            box.lift()
            host.update_idletasks()
            x, y = self._anchor(host, box, host_w, host_h)
        except Exception:  # noqa: BLE001
            return

        self._box = box
        try:
            self._host_geom = host.winfo_geometry()
        except Exception:  # noqa: BLE001
            self._host_geom = None

        def _frame(t: float):
            try:
                box.place(x=x, y=y + _RISE - _RISE * t)
            except Exception:  # noqa: BLE001, S110
                pass

        def _fade(t: float):
            try:
                box.configure(fg_color=motion.lerp_color(
                    Color.CARD_BG, Color.LOG_BG, t))
            except Exception:  # noqa: BLE001, S110
                pass

        motion.animate(box, Anim.TIP_MS, _frame)
        motion.animate(box, Anim.TIP_MS, _fade)

    def _anchor(self, host, box, host_w: int, host_h: int) -> tuple[int, int]:
        """算出卡片坐标（相对宿主窗口），贴着控件并保证不超出边界。"""
        w = int(box.winfo_reqwidth())
        h = int(box.winfo_reqheight())
        wx = self.widget.winfo_rootx() - host.winfo_rootx()
        wy = self.widget.winfo_rooty() - host.winfo_rooty()
        wh = int(self.widget.winfo_height())

        x = wx
        y = wy + wh + _GAP
        if y + h > host_h - _EDGE:                 # 下方装不下 → 翻到上方
            y = wy - h - _GAP
        if y < _EDGE:                              # 上方也装不下 → 贴住上边
            y = min(_EDGE, max(0, host_h - h - _EDGE))
        x = max(_EDGE, min(x, host_w - w - _EDGE))
        return int(x), int(y)

    # ------------------------------------------------------------------
    def _cancel_after(self):
        if self._after_id is None:
            return
        try:
            self.widget.after_cancel(self._after_id)
        except Exception:  # noqa: BLE001, S110
            pass
        self._after_id = None

    def _hide(self, _event=None):
        self._cancel_after()
        box, self._box = self._box, None
        self._host_geom = None
        if box is None:
            return
        try:
            box.destroy()
        except Exception:  # noqa: BLE001, S110
            pass

    def destroy(self):
        """显式清理（控件要销毁时调用也行，挂着的卡片会跟着没）。"""
        self._hide()


def attach_tooltip(widget, text: str | Callable[[], str], *,
                   delay: int = 0,
                   wraplength: int | None = None) -> Tooltip | None:
    """给控件挂一个窗内悬停提示；失败返回 None（绝不影响调用方）。"""
    try:
        return Tooltip(widget, text, delay=delay, wraplength=wraplength)
    except Exception:  # noqa: BLE001
        return None
