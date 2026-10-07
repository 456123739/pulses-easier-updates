"""
overlay.py — 窗内弹窗（整窗遮罩 + 居中玻璃卡片）
------------------------------------------------
玩家反馈："弹窗不是新开窗口，要直接弹"。原来的提示/确认都是 `CTkToplevel`
—— 会变成独立的操作系统窗口（进任务栏、能拖走、和主窗口不同步）。

这里改成**在主窗口内部**画一层遮罩 + 一张居中的玻璃卡片：

  · 遮罩铺满整个窗口（含侧边栏），吃掉所有鼠标事件 → 等效模态
  · Tk 没有透明度，遮罩的"渐暗"用颜色渐变近似
  · 卡片从下方轻浮上来（复用 motion 的缓动）
  · Esc = 取消，Enter = 确定
  · 关闭时先反向播一遍再销毁

接口与原来的 `alert/confirm` 保持一致，调用点不用改。
"""

from __future__ import annotations

from collections.abc import Callable

import customtkinter as ctk

from ...theme import Anim, Color, Font, Size
from .. import motion

_LEVEL_COLOR = {
    "info": Color.ACCENT,
    "warn": Color.WARNING,
    "error": Color.ERROR,
}

CARD_W = 460


class OverlayDialog(ctk.CTkFrame):
    """窗内模态卡片。`on_result(ok)` 在关闭后回调（没有 on_result 就是提示框）。"""

    def __init__(self, parent, title: str, message: str, *,
                 level: str = "info",
                 confirm_text: str | None = None,
                 cancel_text: str | None = None,
                 danger: bool = False,
                 extra_checkbox: tuple[str, Callable[[bool], None]]
                 | None = None,
                 prompt: dict | None = None,
                 on_result: Callable[[bool], None] | None = None):
        host = parent.winfo_toplevel() if parent is not None else None
        super().__init__(host, fg_color=Color.WINDOW_BG, corner_radius=0)
        self._host = host
        self._on_result = on_result
        self._closing = False
        self._checkbox_var = None
        # 输入框模式（prompt）：带 placeholder / 初始值 / 校验
        self._is_prompt = prompt is not None
        self._prompt_var = None
        self._prompt_entry = None
        self._prompt_error = None
        self._validate = None

        # 1) 遮罩铺满窗口
        try:
            self.place(in_=host, x=0, y=0, relwidth=1.0, relheight=1.0)
            self.lift()
        except Exception:  # noqa: BLE001, S110
            pass
        for seq in ("<Button-1>", "<Button-2>", "<Button-3>", "<MouseWheel>"):
            try:
                self.bind(seq, lambda _e: "break")
            except Exception:  # noqa: BLE001, S110
                pass

        # 2) 居中卡片
        card = ctk.CTkFrame(self, fg_color=Color.GLASS_SURFACE,
                            corner_radius=Size.RADIUS_CARD,
                            border_width=1,
                            border_color=Color.GLASS_HIGHLIGHT,
                            width=CARD_W)
        self._card = card
        card.place(relx=0.5, rely=0.5, anchor="center")
        card.grid_columnconfigure(0, weight=1)

        accent = _LEVEL_COLOR.get(level, Color.ACCENT)
        bar = ctk.CTkFrame(card, height=3, fg_color=accent, corner_radius=2)
        bar.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 0))

        ctk.CTkLabel(card, text=title, font=Font.SUBTITLE,
                     text_color=Color.TEXT_PRIMARY, anchor="w",
                     justify="left", fg_color=Color.TRANSPARENT,
                     wraplength=CARD_W - 74)\
            .grid(row=1, column=0, sticky="ew", padx=18, pady=(10, 4))

        ctk.CTkLabel(card, text=message, font=Font.BODY,
                     text_color=Color.TEXT_SECONDARY, anchor="w",
                     justify="left", fg_color=Color.TRANSPARENT,
                     wraplength=CARD_W - 74)\
            .grid(row=2, column=0, sticky="ew", padx=18)

        row = 3
        if prompt is not None:
            self._validate = prompt.get("validate")
            self._prompt_var = ctk.StringVar(
                value=str(prompt.get("initial", "")))
            entry = ctk.CTkEntry(
                card, textvariable=self._prompt_var, font=Font.BODY,
                fg_color=getattr(Color, "INPUT_BG", Color.LOG_BG),
                border_width=0, text_color=Color.TEXT_PRIMARY,
                height=34,
                corner_radius=getattr(Size, "RADIUS_INPUT", 6),
                placeholder_text=str(prompt.get("placeholder", "")))
            entry.grid(row=row, column=0, sticky="ew", padx=18, pady=(12, 2))
            self._prompt_entry = entry
            row += 1
            self._prompt_error = ctk.CTkLabel(
                card, text="", font=Font.TINY, text_color=Color.ERROR,
                fg_color=Color.TRANSPARENT, anchor="w", justify="left",
                wraplength=CARD_W - 74)
            self._prompt_error.grid(row=row, column=0, sticky="ew", padx=18)
            row += 1

        if extra_checkbox is not None:
            text, cb = extra_checkbox[0], extra_checkbox[1]
            self._checkbox_var = ctk.BooleanVar(value=False)
            ctk.CTkCheckBox(card, text=text, variable=self._checkbox_var,
                            font=Font.SMALL, command=lambda: cb(
                                bool(self._checkbox_var.get())),
                            fg_color=Color.ACCENT,
                            hover_color=Color.ACCENT_HOVER,
                            text_color=Color.TEXT_SECONDARY,
                            border_color=Color.BORDER)\
                .grid(row=row, column=0, sticky="w", padx=18, pady=(10, 0))
            row += 1

        btns = ctk.CTkFrame(card, fg_color=Color.TRANSPARENT)
        btns.grid(row=row, column=0, sticky="ew", padx=18, pady=(14, 16))
        btns.grid_columnconfigure((0, 1), weight=1)

        col = 0
        if cancel_text:
            ctk.CTkButton(btns, text=cancel_text, height=34,
                          font=Font.SMALL,
                          corner_radius=Size.RADIUS_BUTTON,
                          fg_color=Color.LOG_BG,
                          hover_color=Color.BORDER,
                          text_color=Color.TEXT_PRIMARY,
                          command=self._on_cancel)\
                .grid(row=0, column=col, sticky="ew", padx=(0, 6))
            col += 1
        if confirm_text:
            ctk.CTkButton(btns, text=confirm_text, height=34,
                          font=Font.SMALL,
                          corner_radius=Size.RADIUS_BUTTON,
                          fg_color=Color.ERROR if danger else Color.ACCENT,
                          hover_color=(Color.ERROR if danger
                                       else Color.ACCENT_HOVER),
                          text_color=(Color.TEXT_PRIMARY if danger
                                      else Color.TEXT_ON_ACCENT),
                          command=self._on_confirm)\
                .grid(row=0, column=col, sticky="ew", padx=(6, 0))

        try:
            self.bind_all("<Escape>", lambda _e: self._on_cancel())
            self.bind_all("<Return>", lambda _e: self._on_confirm())
        except Exception:  # noqa: BLE001, S110
            pass

        self._enter()

        if self._prompt_entry is not None:
            try:
                self.after(120, self._prompt_entry.focus_set)
            except Exception:  # noqa: BLE001, S110
                pass

    # ------------------------------------------------------------------
    def _enter(self):
        """遮罩渐暗 + 卡片上浮。"""
        card = self._card
        try:
            h = max(1, self._host.winfo_height())
        except Exception:  # noqa: BLE001
            h = 800
        shift = Anim.RISE_PX / h

        def _dim(t: float):
            try:
                self.configure(fg_color=motion.lerp_color(
                    Color.WINDOW_BG, "#0B0B0D", t))
            except Exception:  # noqa: BLE001, S110
                pass

        motion.animate(self, Anim.DIALOG_MS, _dim)

        def _place(v: float):
            try:
                card.place(relx=0.5, rely=v, anchor="center")
            except Exception:  # noqa: BLE001, S110
                pass

        motion.slide(card, lambda: 0.5 + shift, _place, 0.5,
                     duration=Anim.DIALOG_MS)

    def _leave(self, after):
        """遮罩渐亮 + 卡片下沉，然后销毁。"""
        card = self._card
        try:
            h = max(1, self._host.winfo_height())
        except Exception:  # noqa: BLE001
            h = 800
        shift = Anim.RISE_PX / h

        def _undim(t: float):
            try:
                self.configure(fg_color=motion.lerp_color(
                    "#0B0B0D", Color.WINDOW_BG, t))
            except Exception:  # noqa: BLE001, S110
                pass

        def _done():
            self.destroy()
            after()

        motion.slide(card, lambda: 0.5, lambda v: card.place(
            relx=0.5, rely=v, anchor="center"), 0.5 + shift,
            duration=Anim.DIALOG_MS)
        motion.animate(self, Anim.DIALOG_MS, _undim, _done)

    # ------------------------------------------------------------------
    def _prompt_text(self) -> str:
        if self._prompt_var is None:
            return ""
        try:
            return str(self._prompt_var.get() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _set_prompt_error(self, text: str):
        try:
            if self._prompt_error is not None:
                self._prompt_error.configure(text=text)
        except Exception:  # noqa: BLE001, S110
            pass

    def _check_prompt(self) -> tuple[bool, str]:
        """有校验器就过一遍；返回 (是否放行, 最终文本)。"""
        text = self._prompt_text()
        if self._validate is None:
            return True, text
        try:
            ok, normalized, err = self._validate(text)
        except Exception:  # noqa: BLE001
            return True, text
        if not ok:
            self._set_prompt_error(str(err or "输入不合法"))
            return False, text
        self._set_prompt_error("")
        return True, str(normalized)

    def _on_confirm(self):
        if self._closing:
            return
        text = ""
        if self._is_prompt:
            passed, text = self._check_prompt()
            if not passed:
                return
        self._closing = True
        cb = self._on_result
        self._leave(lambda: self._fire(cb, True, text))

    def _on_cancel(self):
        if self._closing:
            return
        self._closing = True
        cb = self._on_result
        self._leave(lambda: self._fire(cb, False, ""))

    def _fire(self, cb, ok: bool, text: str = ""):
        if cb is None:
            return
        try:
            if self._is_prompt:
                cb(ok, text)
            else:
                cb(ok)
        except TypeError:
            # 回调只收一个参数（老调用点）→ 退回老签名
            try:
                cb(ok)
            except Exception:  # noqa: BLE001, S110
                pass
        except Exception:  # noqa: BLE001, S110
            pass

    def destroy(self):
        try:
            self.unbind_all("<Escape>")
            self.unbind_all("<Return>")
        except Exception:  # noqa: BLE001, S110
            pass
        super().destroy()


def alert(parent, title: str, message: str, level: str = "info",
          on_close: Callable[[], None] | None = None) -> OverlayDialog:
    return OverlayDialog(parent, title, message, level=level,
                         confirm_text="知道了",
                         on_result=(lambda _ok: on_close())
                         if on_close else None)


def confirm(parent, title: str, message: str,
            confirm_text: str = "确定", cancel_text: str = "取消",
            level: str = "info", danger: bool = False,
            on_result: Callable[[bool], None] | None = None,
            extra_checkbox: tuple[str, Callable[[bool], None]]
            | None = None) -> OverlayDialog:
    return OverlayDialog(parent, title, message, level=level,
                         confirm_text=confirm_text, cancel_text=cancel_text,
                         danger=danger, on_result=on_result,
                         extra_checkbox=extra_checkbox)


def prompt(parent, title: str, message: str, *,
           placeholder: str = "", initial: str = "",
           confirm_text: str = "确定", cancel_text: str = "取消",
           level: str = "info", validate=None,
           on_result: Callable[[bool, str], None] | None = None
           ) -> OverlayDialog:
    """带一个输入框的窗内弹窗；`validate(text) -> (ok, 归一化文本, 错误)`。"""
    return OverlayDialog(parent, title, message, level=level,
                         confirm_text=confirm_text, cancel_text=cancel_text,
                         prompt={"placeholder": placeholder,
                                 "initial": initial,
                                 "validate": validate},
                         on_result=on_result)
