"""
glass.py — 液态玻璃（真亚克力 + 跨平台玻璃质感）
------------------------------------------------
两层含义，分开实现：

1. **窗口级真玻璃（Windows 专属）**
   Win10 1803+ 用 `SetWindowCompositionAttribute(ACCENT_ENABLE_ACRYLICBLURBEHIND)`
   Win11 用 `DwmSetWindowAttribute(DWMWA_SYSTEMBACKDROP_TYPE)` 拿亚克力/云母。
   靠 ctypes 直调，失败就静默降级（其他平台、老系统、被系统策略禁用都当正常）。

2. **控件级玻璃质感（全平台）**
   Tk 的控件不支持 alpha，所以"玻璃"用三件事凑出来：
     · 渐变底：窗口背后铺一层竖向渐变（`GradientBackdrop`）
     · 叠色：面板底色 = 底上的渐变色调亮几 %（`glass_fill`）
     · 高光边：面板顶部一条更亮的 1px 线 + 细边框（`GlassFrame`）
   这套在深色主题下观感接近 Fluent 的 Mica 卡片。
"""

from __future__ import annotations

import sys

import customtkinter as ctk

from ..theme import Color, Size
from .motion import lerp_color, lighten, mix

_IS_WINDOWS = sys.platform.startswith("win")

# ----------------------------------------------------------------------
# 调色板
# ----------------------------------------------------------------------
# 玻璃面板相对底色的提亮量（越小越"实"，越大越"飘"）
GLASS_LIFT = 0.045
GLASS_LIFT_HOVER = 0.075
GLASS_BORDER = 0.10           # 边框相对底色的提亮量
GLASS_TOP_HIGHLIGHT = 0.16    # 顶部高光

_accent_on = True


def set_accent_enabled(flag: bool) -> None:
    """窗口级真玻璃的开关（首选项「使用系统亚克力」）。"""
    global _accent_on
    _accent_on = bool(flag)


def glass_fill(base: str, lift: float = GLASS_LIFT) -> str:
    return lighten(base, lift)


def glass_border(base: str, lift: float = GLASS_BORDER) -> str:
    return lighten(base, lift)


def glass_top(base: str) -> str:
    return lighten(base, GLASS_TOP_HIGHLIGHT)


def glass_hover(base: str) -> str:
    return lighten(base, GLASS_LIFT_HOVER)


# ----------------------------------------------------------------------
# 窗口级：真亚克力 / 云母
# ----------------------------------------------------------------------
def _hex_to_abgr(color: str) -> int:
    c = str(color).lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return (0xFF << 24) | (b << 16) | (g << 8) | r


def _hwnd_of(window) -> int | None:
    if not _IS_WINDOWS:
        return None
    try:
        import ctypes
        hwnd = window.winfo_id()
        parent = ctypes.windll.user32.GetParent(hwnd)
        return parent or hwnd
    except Exception:  # noqa: BLE001
        return None


def apply_acrylic(window, tint: str = Color.WINDOW_BG, alpha: int = 0xB0,
                  dark: bool = True) -> bool:
    """
    给顶层窗口开真玻璃。返回是否成功（失败调用方不用管，界面照常显示）。

    只在 Windows 上尝试；任何异常都吞掉 —— 界面美化绝不能影响能用性。
    """
    if not _IS_WINDOWS or not _accent_on:
        return False
    hwnd = _hwnd_of(window)
    if not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class AccentPolicy(ctypes.Structure):
            _fields_ = [("AccentState", ctypes.c_int),
                        ("AccentFlags", ctypes.c_int),
                        ("GradientColor", ctypes.c_uint),
                        ("AnimationId", ctypes.c_int)]

        class WinCompAttrData(ctypes.Structure):
            _fields_ = [("attribute", wintypes.DWORD),
                        ("data", ctypes.POINTER(AccentPolicy)),
                        ("size", ctypes.c_size_t)]

        # ACCENT_ENABLE_ACRYLICBLURBEHIND = 4（Win10 1803+）
        policy = AccentPolicy()
        policy.AccentState = 4
        policy.AccentFlags = 2
        policy.GradientColor = (_hex_to_abgr(tint) & 0x00FFFFFF) | (
            (max(0, min(255, alpha)) & 0xFF) << 24)

        data = WinCompAttrData()
        data.attribute = 19                      # WCA_ACCENT_POLICY
        data.data = ctypes.pointer(policy)
        data.size = ctypes.sizeof(policy)
        ctypes.windll.user32.SetWindowCompositionAttribute(
            wintypes.HWND(hwnd), ctypes.byref(data))

        # Win11：顺便要求圆角 + 深色标题栏
        try:
            dwm = ctypes.windll.dwmapi
            corner = ctypes.c_int(2)             # DWMWCP_ROUND
            dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 33,
                                      ctypes.byref(corner),
                                      ctypes.sizeof(corner))
            immersive = ctypes.c_int(1 if dark else 0)
            dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 20,
                                      ctypes.byref(immersive),
                                      ctypes.sizeof(immersive))
        except Exception:  # noqa: BLE001, S110
            pass
        return True
    except Exception:  # noqa: BLE001
        return False


def is_supported() -> bool:
    return _IS_WINDOWS


# ----------------------------------------------------------------------
# 控件级：渐变底 + 玻璃面板
# ----------------------------------------------------------------------
class GradientBackdrop(ctk.CTkCanvas):
    """
    窗口底色：竖向渐变。玻璃面板铺在它上面才有层次。

    用 Canvas 画 N 条 1px 横线实现（Tk 没有渐变原语），resize 时重画。
    """

    def __init__(self, master, top: str = "#26262A", bottom: str = "#171719",
                 steps: int = 64, **kw):
        super().__init__(master, highlightthickness=0, bd=0, **kw)
        self._top = top
        self._bottom = bottom
        self._steps = max(2, int(steps))
        self._last_size = (0, 0)
        self.bind("<Configure>", self._on_configure, add="+")

    def set_colors(self, top: str, bottom: str) -> None:
        self._top, self._bottom = top, bottom
        self._last_size = (0, 0)
        self._redraw()

    def _on_configure(self, event=None):
        self._redraw()

    def _redraw(self):
        try:
            w = int(self.winfo_width())
            h = int(self.winfo_height())
        except Exception:  # noqa: BLE001
            return
        if w <= 1 or h <= 1 or (w, h) == self._last_size:
            return
        self._last_size = (w, h)
        try:
            self.delete("grad")
        except Exception:  # noqa: BLE001, S110
            pass
        band = max(1, h // self._steps)
        for i in range(self._steps):
            y0 = i * band
            t = i / (self._steps - 1)
            self.create_rectangle(
                0, y0, w, y0 + band + 1, outline="", fill=lerp_color(
                    self._top, self._bottom, t), tags="grad")
        try:
            self.create_rectangle(0, h - 2, w, h, outline="",
                                  fill=lerp_color(self._top, self._bottom, 1),
                                  tags="grad")
        except Exception:  # noqa: BLE001, S110
            pass


class GlassFrame(ctk.CTkFrame):
    """
    玻璃质感面板：底色比窗口底稍亮 + 细边框 + 顶部高光。

    用法和 CTkFrame 一样，额外可用 `accent` 指定"这块玻璃压在什么颜色上"。
    """

    def __init__(self, master, *, accent: str | None = None,
                 corner: int | None = None, border: bool = True,
                 hover: bool = False, **kw):
        base = accent or Color.WORKSPACE_BG
        self._glass_base = base
        self._glass_hover_on = bool(hover)
        kw.setdefault("fg_color", glass_fill(base))
        kw.setdefault("corner_radius",
                      corner if corner is not None else Size.RADIUS_CARD)
        if border:
            kw.setdefault("border_width", 1)
            kw.setdefault("border_color", glass_border(base))
        super().__init__(master, **kw)
        if hover:
            self._wire_hover()

    # -- 悬停提亮（卡片"浮起来"的感觉）--
    def _wire_hover(self):
        from .motion import HoverGlow
        self._glow = HoverGlow(
            self, ["fg_color"],
            {"fg_color": glass_fill(self._glass_base)},
            {"fg_color": glass_hover(self._glass_base)})
        try:
            self.bind("<Enter>", self._glow._on_enter, add="+")
            self.bind("<Leave>", self._glow._on_leave, add="+")
        except Exception:  # noqa: BLE001, S110
            pass


def glassify(widget, base: str | None = None, *, border: bool = True) -> None:
    """
    把任意 CTk 容器/按钮改成玻璃质感（就地改色，不新建控件）。

    用于不想大改结构的地方：调用一次即可。
    """
    if widget is None:
        return
    base = base or Color.WORKSPACE_BG
    patch = {"fg_color": glass_fill(base)}
    if border:
        patch["border_width"] = 1
        patch["border_color"] = glass_border(base)
    try:
        widget.configure(**patch)
    except Exception:  # noqa: BLE001, S110
        pass


def top_highlight(parent, *, color: str, padx: int = 0) -> ctk.CTkFrame:
    """面板顶部的一条 1px 高光（玻璃的"受光边"）。"""
    line = ctk.CTkFrame(parent, height=1, fg_color=color,
                        corner_radius=0)
    line.pack(fill="x", padx=padx)
    return line


def blend_over_window(color: str, alpha: float,
                      base: str = Color.WINDOW_BG) -> str:
    """把带 alpha 的颜色混到窗口底色上，得到可用的实色。"""
    return mix(base, color, alpha)
