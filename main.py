"""
Pulses Easier 程序入口
------------------------------------------------
两套界面，本文件负责选哪一套、以及新界面起不来时退回旧界面。

界面选择（优先级从高到低）：
  PULSES_UI=web|auto|tk  →  首选项里的「界面」（~/.pulses_easier/config.json）
                          →  DEFAULT_UI_MODE（app/core/database.py，当前 "auto"）
    auto = 先起新界面，WebView2 缺失 / 没就绪 / 异常退出 → 继续走 Tk（默认）
    web  = 只起新界面，失败直接报错（调试用）
    tk   = 只用旧界面

旧界面（Tk）启动流程：
  1. 创建主窗口实例（UI 构建在 __init__ 完成）
  2. 主窗口以屏幕外坐标映射，双端预热（玩家端 + 开发者端）
  3. 预热完成 → 移回屏幕中心 → withdraw
  4. 显示启动页；boot 任务后台跑
  5. boot 完成 → on_boot_done() → deiconify → 主界面
"""

import os
import sys
try:
    import multiprocessing
    multiprocessing.freeze_support()
except Exception:
    pass
import time
import traceback
from pathlib import Path

# 打包成 exe 之后，子进程入口要自己分发：
# 冻结环境的 sys.executable 就是本 exe，`-m app.core.preview_worker` 不再可用，
# 所以主程序要能在构建 GUI 之前先把"预览子进程"这类请求接掉。
if len(sys.argv) >= 3 and sys.argv[1] == "--preview-worker":
    from app.core.preview_worker import main as _preview_main
    sys.exit(_preview_main(sys.argv[2:]))

# 新界面的"受监督子进程"入口：由 launch.child_command() 拉起，页面加载完成后写就绪文件，
# 父进程超时没等到就杀掉它、退回 Tk——WebView2 卡死时玩家也不会看到黑屏。
# 注意：当前默认的 auto 路径不走这里（见下方 _start_web_ui 的注释），
# 只有显式跑 app/ui_web/launch.py 这套受监督启动时才会用到。
if len(sys.argv) >= 2 and sys.argv[1] == "--web-host":
    if len(sys.argv) >= 3:
        os.environ["PULSES_WEB_READY"] = sys.argv[2]
    from app.ui_web import host as _host_child
    sys.exit(_host_child.run([]))

# 界面选择：
#   默认（auto，见 app/core/database.py 的 DEFAULT_UI_MODE）
#                 → 先在本进程里起新界面，起不来/异常退出就继续走 Tk
#   PULSES_UI=web → 强制新界面（调试/尝鲜），起不来直接报错
#   PULSES_UI=tk  → 强制旧界面（稳定版）
def _start_web_ui() -> int:
    """在本进程里跑新界面，返回进程退出码（0 = 正常关闭）。"""
    from app.ui_web import host as _web_host
    return int(_web_host.run(sys.argv[1:]) or 0)


def _warn(text: str) -> None:
    """写一行诊断到 stderr：windowed 打包里 sys.stderr 可能是 None，不能让它崩。"""
    try:
        print(text, file=sys.stderr)
    except Exception:                                # noqa: BLE001, S110
        pass


def _write_startup_diag(reason: str, detail: str) -> None:
    """把"为什么退回兼容界面"写到用户找得到的地方。

    玩家反馈"装了 WebView2 还是兼容界面"时，靠这一份就能分清是没装、
    装的位置没被识别，还是打包缺组件（pythonnet/clr）——不用再猜。
    """
    body = (f"Pulses Easier 启动诊断\n"
            f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"原因：{reason}\n\n{detail}\n")
    targets = []
    try:
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) \
            else Path.cwd()
        targets.append(base / "logs" / "startup-error.txt")
    except Exception:                                # noqa: BLE001, S110
        pass
    try:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home())
        targets.append(Path(local) / "Pulses Easier" / "startup-error.txt")
    except Exception:                                # noqa: BLE001, S110
        pass
    for path in targets:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        except Exception:                            # noqa: BLE001, S110
            pass
    # 原生验收用：日志里明确写"这次走的是兼容界面 + 原因"
    log = os.environ.get("PULSES_WEB_LOG", "")
    if log:
        try:
            Path(log).parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"web-fallback: {reason}\n")
        except Exception:                            # noqa: BLE001, S110
            pass


def _self_check() -> int:
    """`Pulses Easier.exe --self-check`：不建窗口，把启动依赖一次问清。

    打包后最难查的就是 pythonnet(.NET 运行时) 与 WebView2 运行时这两层。
    结论打成 JSON（stdout + exe 同级 logs/self-check.json），用户复制一句、
    CI 也能直接断言——不用再靠"兼容界面横幅"远程猜。
    """
    import json as _json
    from app.core import __version__ as _version
    from app.ui_web import launch as _launch

    web_ok, web_why = _launch.probe_runtime()
    clr_ok, clr_why = _launch.clr_probe()
    try:
        import webview as _wv
        pywebview = getattr(_wv, "__version__", "?")
    except Exception as _exc:                        # noqa: BLE001
        pywebview = f"import 失败：{_exc.__class__.__name__}: {_exc}"
    info = {
        "version": str(_version),
        "python": ".".join(str(x) for x in sys.version_info[:3]),
        "frozen": bool(getattr(sys, "frozen", False)),
        "platform": sys.platform,
        "webview2": {"ok": web_ok, "detail": web_why},
        "pythonnet": {"ok": clr_ok, "detail": clr_why},
        "pywebview": pywebview,
    }
    text = _json.dumps(info, ensure_ascii=False, indent=2)
    if not info["pythonnet"]["ok"] or not info["webview2"]["ok"]:
        _warn("[warn] 依赖自检未通过：\n" + text)
    try:
        print(text)
    except Exception:                                # noqa: BLE001, S110
        pass
    try:
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) \
            else Path.cwd()
        (base / "logs").mkdir(parents=True, exist_ok=True)
        (base / "logs" / "self-check.json").write_text(text, encoding="utf-8")
    except Exception:                                # noqa: BLE001, S110
        pass
    return 0 if (web_ok and clr_ok) else 1


def _saved_ui_mode() -> str:
    """首选项里选的界面；没配过就用 DEFAULT_UI_MODE（"auto"），读配置失败也回落到它。"""
    try:
        from app.core import database
        return database.get_ui_mode()
    except Exception:  # noqa: BLE001
        return "tk"


if __name__ == "__main__" and "--self-check" in sys.argv:
    # 依赖体检：不建窗口、不读首选项，退出码 = 两层依赖是否都就绪
    raise SystemExit(_self_check())

_ui = (os.environ.get("PULSES_UI", "").strip().lower()
       or _saved_ui_mode())
_WEB_FALLBACK_REASON = ""
# pythonnet 自检结论（在下面的 try 里赋值；先置空，保证任何一步提前失败时
# 回退分支也能安全引用 —— 别再踩"函数内/异常分支里变量还没赋值"的坑）
_clr_why = ""
# 只有"当作脚本运行"才启动界面：测试/CI 里 import main 不能顺手拉起一个窗口
if __name__ == "__main__" and _ui in ("web", "auto", ""):
    _stage = os.environ.get("PULSES_E2E_STAGE", "")
    if _stage:
        try:
            Path(_stage).write_text("main-web", encoding="utf-8")
        except Exception:                          # noqa: BLE001, S110
            pass
    try:
        import webview
        # 顺手把版本写进日志：反馈"新界面起不来"时能直接对上是哪套依赖
        _warn(f"[info] pywebview {getattr(webview, '__version__', '?')}")
        from app.ui_web import launch
        _ok, _why = launch.probe_runtime()
        if not _ok:
            raise RuntimeError(_why)
        if sys.platform == "win32":
            _clr_ok, _clr_why = launch.clr_probe()
            if not _clr_ok:
                # 别在这里判死：pythonnet 有自己的运行时兜底（默认 → coreclr），
                # 我们抢先拦下只会把"能跑的机器"也退回兼容界面。留痕，让
                # pywebview 真去起一次；真失败时带上来的是它的原始异常。
                _warn(f"[warn] pythonnet 自检没通过：{_clr_why}")
        if _ui == "web":
            raise SystemExit(_start_web_ui())
        # auto：在本进程里起新界面。打包后的受监督子进程在这套环境里起不来
        # （子进程里 WebView2 就绪不了），实测"本进程 + 失败退回 Tk"更稳。
        _rc = _start_web_ui()
        if _rc == 0:
            raise SystemExit(0)
        raise RuntimeError(f"新界面没就绪（退出码 {_rc}），退回旧界面")
    except SystemExit:
        raise
    except Exception as _exc:                      # noqa: BLE001
        _WEB_FALLBACK_REASON = str(_exc) or _exc.__class__.__name__
        if _clr_why and "pythonnet" not in _WEB_FALLBACK_REASON \
                and "clr" not in _WEB_FALLBACK_REASON.lower():
            _WEB_FALLBACK_REASON += f"（pythonnet 自检：{_clr_why}）"
        import traceback as _tb
        _txt = _tb.format_exc()
        _log = Path(os.environ.get("PULSES_E2E_REPORT", "") + ".err") \
            if os.environ.get("PULSES_E2E_REPORT") else None
        try:
            if _log is not None:
                _log.write_text(_txt, encoding="utf-8")
            else:
                print("[warn] 新界面启动失败，退回 Tk：\n" + _txt,
                      file=sys.stderr)
        except Exception:                          # noqa: BLE001, S110
            pass
        try:
            _write_startup_diag(_WEB_FALLBACK_REASON, _txt)
        except Exception:                          # noqa: BLE001, S110
            pass
        if _ui == "web":
            raise
        # auto：继续往下走 Tk

import customtkinter as ctk

try:
    from tkinterdnd2 import TkinterDnD
    _DND_IMPORT_OK = True
except Exception:  # noqa: BLE001
    TkinterDnD = None          # type: ignore[assignment]
    _DND_IMPORT_OK = False


if _DND_IMPORT_OK:
    class DnDAppBase(ctk.CTk, TkinterDnD.DnDWrapper):   # type: ignore[misc]
        def __init__(self):
            super().__init__()
            try:
                self.TkdndVersion = TkinterDnD._require(self)  # type: ignore[union-attr]
            except Exception as e:  # noqa: BLE001
                print(f"[warn] tkinterdnd2 初始化失败，拖拽不可用：{e}",
                      file=sys.stderr)
else:
    class DnDAppBase(ctk.CTk):   # type: ignore[no-redef]
        def __init__(self):
            super().__init__()


class FallbackAppBase(ctk.CTk):
    def __init__(self):
        super().__init__()


def _pick_app_base():
    if _DND_IMPORT_OK:
        return DnDAppBase, True
    return FallbackAppBase, False


def _setup_frozen_logging() -> None:
    """
    打包后（--windowed，没有控制台）把 stdout/stderr 落到日志文件。

    否则进程崩在窗口创建之前，玩家只能报"双击没反应"，我们什么线索都没有。
    位置：优先 <exe 所在目录>/logs/（便携包），不可写则退回
         ~/.pulses_easier/logs/。
    """
    if not getattr(sys, "frozen", False):
        return
    stream = None
    candidates = []
    try:
        candidates.append(Path(sys.executable).resolve().parent / "logs")
    except Exception:  # noqa: BLE001, S110
        pass
    candidates.append(Path.home() / ".pulses_easier" / "logs")
    for d in candidates:
        try:
            d.mkdir(parents=True, exist_ok=True)
            stream = open(d / "pulses-easier.log", "a",   # noqa: SIM115
                          encoding="utf-8", buffering=1)
            break
        except OSError:
            continue
    if stream is None:
        return
    sys.stdout = stream
    sys.stderr = stream
    try:
        from app.core import __version__ as _ver
    except Exception:  # noqa: BLE001
        _ver = "?"
    stream.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} "
                 f"启动 Pulses Easier v{_ver} =====\n")
    print(f"[info] 日志文件：{stream.name}")


def main():
    _setup_frozen_logging()
    if _WEB_FALLBACK_REASON:
        # 给 Tk 主窗口一个可读的原因：不要再让玩家以为“新界面就长这样”
        os.environ["PULSES_WEB_FALLBACK"] = _WEB_FALLBACK_REASON
    try:
        # 记一行资源目录：出问题时看日志就知道 logo 是从哪读的
        from app.paths import assets_dir
        print(f"[info] 资源目录：{assets_dir()}")
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        from app.ui.main_window import MainWindow
    except Exception:  # noqa: BLE001
        print("[error] 无法导入主窗口模块，请检查项目结构是否完整：",
              file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)

    AppBase, dnd_ok = _pick_app_base()
    WindowClass = type("WindowClass", (MainWindow, AppBase), {})

    try:
        app = WindowClass()
    except Exception:  # noqa: BLE001
        print("[error] 主窗口创建失败：", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)

    if not dnd_ok:
        print("[info] 当前处于无拖拽模式，可点击拖入框选择文件。",
              file=sys.stderr)

    # 屏幕外预热（双端布局）
    try:
        app.prepare_offscreen_warmup()
    except Exception:  # noqa: BLE001
        traceback.print_exc()

    # 隐藏，显示启动页
    try:
        app.withdraw()
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        from app.ui.splash import SplashScreen
        splash = SplashScreen(app, on_done=app.on_boot_done,
                              boot_tasks=app.get_boot_tasks())
        splash.lift()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        try:
            app.deiconify()
            app.on_boot_done()
        except Exception:  # noqa: BLE001, S110
            pass

    def _show_watchdog():
        """兜底：启动页/预热卡住时也要把主窗口亮出来，不能只在后台跑。"""
        try:
            if app.winfo_viewable():
                return
            print("[warn] 15s 内没看到窗口，强制显示主界面", file=sys.stderr)
            try:
                app.deiconify()
                app.lift()
                app.focus_force()
            except Exception:                      # noqa: BLE001, S110
                pass
            try:
                app.on_boot_done()
            except Exception:                      # noqa: BLE001
                traceback.print_exc()
        except Exception:                          # noqa: BLE001
            traceback.print_exc()

    try:
        app.after(15000, _show_watchdog)
    except Exception:                              # noqa: BLE001, S110
        pass

    try:
        app.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        # 退出前清理解压/合并副本（os._exit 会跳过 TemporaryDirectory 的
        # finalizer 与 atexit，所以必须显式清）
        try:
            app.on_exit_cleanup()
        except Exception:  # noqa: BLE001, S110
            pass
        # 强制退出：防止非 daemon 线程（如 ThreadPoolExecutor worker）
        # 阻止进程结束。文件句柄由 OS 回收。
        # 这里**不能**写 `import os`：函数里出现 import 会把 os 变成局部变量，
        # 于是函数开头 `os.environ[...]`（WebView2 缺失时的回退原因）直接
        # UnboundLocalError —— 恰好只在"退回旧界面"的机器上崩。
        try:
            os._exit(0)
        except Exception:  # noqa: BLE001, S110
            pass


if __name__ == "__main__":
    main()