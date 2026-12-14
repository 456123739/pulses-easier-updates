"""
launch.py — 新界面的受监督启动
------------------------------------------------
WebView2 在某些机器/会话里会"卡在起窗"（不报错也不出画面）。这里提供一条
受监督路径：父进程拉起一个子进程跑新界面，子进程在页面加载完成后写一个就绪
文件；父进程等不到就杀掉它、自己退回 Tk。

⚠️ 当前 main.py 的默认路径不走这里：0.10.4 起 `auto` 改为**在本进程里**起新界面，
异常/非 0 退出再退回 Tk（打包环境里子进程的 WebView2 反而起不来）。
本模块只在显式运行 `python -m app.ui_web.launch`（或测试）时生效。

    python -m app.ui_web.launch     → 受监督启动；就绪超时/子进程崩溃时返回 None
                                      （调用方据此退回 Tk；单独运行时直接退出）
    PULSES_UI=web                   → 在 main.py 进程内直接跑（调试用，失败就抛）
    PULSES_UI=tk                    → 只用 Tk
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BOOT_TIMEOUT = 25.0            # 等"页面加载完成"的最长时间（秒）


def child_command(ready_path: str, entry: str | None = None) -> list[str]:
    """受监督子进程的启动命令：冻结版直接复用 exe，源码版用 python + 入口脚本。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--web-host", ready_path]
    # 源码运行：子进程必须是 main.py —— 它负责分发 --web-host 到 host.run()
    # （用 launch.py 自己当入口会再跑一遍 run_supervised，变成套娃）
    script = entry or str(Path(__file__).resolve().parents[2] / "main.py")
    return [sys.executable, script, "--web-host", ready_path]


def _quiet_kwargs() -> dict:
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kwargs


def run_supervised(entry: str | None = None,
                   timeout: float | None = None) -> int | None:
    """跑新界面子进程。

    返回：正常关闭 → 退出码；子进程自己退出 → 它的退出码；
    超时没等到就绪文件 → None（调用方据此退回 Tk）。
    """
    limit = BOOT_TIMEOUT if timeout is None else timeout
    fd, ready_path = tempfile.mkstemp(prefix="pulses-web-", suffix=".ready")
    os.close(fd)
    try:
        os.unlink(ready_path)
    except OSError:
        pass

    if getattr(sys, "frozen", False):
        cwd = Path(sys.executable).parent
    else:
        # 与 child_command 的入口保持一致：源码下子进程是 main.py，cwd 必须是项目根
        cwd = Path(entry).resolve().parent if entry else Path(__file__).resolve().parents[2]
    try:
        proc = subprocess.Popen(  # noqa: S603
            child_command(ready_path, entry),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(cwd),
            **_quiet_kwargs())
    except Exception:                                # noqa: BLE001
        return None

    deadline = time.time() + limit
    ready = False
    while time.time() < deadline:
        if os.path.exists(ready_path):
            ready = True
            break
        if proc.poll() is not None:
            _cleanup(ready_path)
            # 还没加载完就退了：非 0 一律当成失败，让上层退回 Tk
            return 0 if proc.returncode == 0 else None
        time.sleep(0.1)
    _cleanup(ready_path)
    if not ready:
        _kill_tree(proc)
        return None
    return proc.wait()


def _kill_tree(proc) -> None:
    """子进程可能带着 WebView2 的子进程，必须连树一起杀，否则会留在后台空转。"""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],  # noqa: S603,S607
                           capture_output=True, timeout=10, check=False)
        else:
            proc.kill()
        proc.wait(timeout=5)
    except Exception:                                # noqa: BLE001, S110
        pass


def _cleanup(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# WebView2 Evergreen 运行时的固定产品 GUID（EdgeUpdate 用它登记已安装版本）
WEBVIEW2_CLIENT_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def _runtime_from_registry() -> str:
    """从 EdgeUpdate 的登记项读 WebView2 版本；返回版本号或空串。

    Win11 上运行时可能只在注册表里登记（文件在 Edge 自己的目录里），
    只扫 Program Files 会把"装了运行时"的机器误判成没有。
    """
    try:
        import winreg
    except Exception:                                # noqa: BLE001
        return ""
    keys = [
        (winreg.HKEY_LOCAL_MACHINE,
         "SOFTWARE\\WOW6432Node\\Microsoft\\EdgeUpdate\\Clients\\"
         + WEBVIEW2_CLIENT_GUID),
        (winreg.HKEY_LOCAL_MACHINE,
         "SOFTWARE\\Microsoft\\EdgeUpdate\\Clients\\" + WEBVIEW2_CLIENT_GUID),
        (winreg.HKEY_CURRENT_USER,
         "Software\\Microsoft\\EdgeUpdate\\Clients\\" + WEBVIEW2_CLIENT_GUID),
    ]
    for root, path in keys:
        try:
            with winreg.OpenKey(root, path) as key:
                version, _ = winreg.QueryValueEx(key, "pv")
        except OSError:
            continue
        except Exception:                            # noqa: BLE001
            continue
        version = str(version or "").strip()
        if version and version != "0.0.0.0":
            return version
    return ""


def _on_windows() -> bool:
    """单独成函数：测试里替换它比改 sys.platform 安全（后者会让 pathlib 走 Windows 分支）。"""
    return sys.platform == "win32"


def probe_runtime() -> tuple[bool, str]:
    """(能不能起新界面, 人能读的原因)。

    原因会显示在兼容界面的横幅里、也会写进启动错误文件——玩家反馈"装了
    WebView2 还是兼容界面"时，靠它就能分清是"没装"、"装在哪没找到"，
    还是"打包缺组件（pythonnet/clr）"。
    """
    if not _on_windows():
        return True, "非 Windows：交给系统 WebKit/GTK"
    if os.environ.get("PULSES_FORCE_WEB", "").strip():
        return True, "已按 PULSES_FORCE_WEB 强制尝试新界面"

    bases = [os.environ.get("LOCALAPPDATA", ""),
             os.environ.get("ProgramFiles(x86)", ""),
             os.environ.get("ProgramFiles", "")]
    seen_dir = ""
    for base in bases:
        if not base:
            continue
        root = Path(base) / "Microsoft" / "EdgeWebView" / "Application"
        if not root.is_dir():
            continue
        seen_dir = str(root)
        try:
            for sub in root.iterdir():
                if (sub / "msedgewebview2.exe").is_file():
                    return True, f"找到运行时：{sub}"
        except OSError:
            continue

    version = _runtime_from_registry()
    if version:
        return True, f"注册表登记了 WebView2 {version}"

    # 最后看一次 Edge 本体：某些精简系统只有 Edge、没有独立运行时目录，
    # 这时 pywebview 仍可能通过 WebView2Loader 找到内核，值得一试。
    for base in bases[:1] + bases[1:2]:
        if not base:
            continue
        edge = Path(base) / "Microsoft" / "Edge" / "Application"
        if edge.is_dir():
            return True, f"只找到 Edge 本体（{edge}），尝试用它的 WebView2 内核"

    if seen_dir:
        return False, f"{seen_dir} 存在，但里面没有 msedgewebview2.exe"
    return False, ("没找到 Microsoft Edge WebView2 运行时"
                   "（已查 %LOCALAPPDATA%、Program Files、Program Files (x86) 与注册表）")


def _try_import_clr():
    """导入 pythonnet（`clr`）：允许环境变量指定 .NET 运行时。"""
    import clr
    return clr


def _self_heal_clr() -> tuple[bool, str]:
    """没有 clr 模块时，直接用 pythonnet 加载 .NET 运行时。

    等价于 pythonnet 自带的 `clr.py`（`from pythonnet import load; load()`），
    但把它写在代码里，打包漏收那个文件也能起来。
    """
    try:
        import pythonnet
        pythonnet.load()
    except Exception as exc:                          # noqa: BLE001
        return False, f"{exc.__class__.__name__}: {exc}"
    try:
        _try_import_clr()
    except Exception as exc:                          # noqa: BLE001
        return False, f"运行时已加载但 clr 仍不可用：{exc.__class__.__name__}: {exc}"
    return True, "pythonnet 就绪（自愈：直接 load 运行时）"


def clr_probe() -> tuple[bool, str]:
    """新界面在 Windows 上要 pythonnet；返回 (可用, 人能读的说明)。

    失败要分清（玩家反馈"缺 pythonnet"时靠这句定位）：
      * 顶层 clr 模块不在包里 → 能自愈的先自愈（pythonnet.load），
        治不了才报"打包缺 clr 模块"；
      * 模块在、.NET 运行时加载失败 → 把真实报错原样带上
        （缺 .NET Framework / 位数不对 / 被杀软拦，报错各不相同）。

    注意：不在这里替 pywebview 抢着改 `PYTHONNET_RUNTIME=coreclr` ——
    coreclr 还要求 `PYTHONNET_CORECLR_RUNTIME_CONFIG` 指向合法的
    runtimeconfig，只改前者只会换来一个更难懂的错。真起不来时宿主会退回
    兼容界面，并把 webview 的原始异常写进诊断文件。
    """
    if not _on_windows():
        return True, "非 Windows 不需要 pythonnet"
    try:
        _try_import_clr()
        return True, "pythonnet 就绪"
    except Exception as _first:                       # noqa: BLE001
        first = f"{_first.__class__.__name__}: {_first}"
        missing = isinstance(_first, ModuleNotFoundError) \
            and "clr" in str(_first)
    if not missing:
        return False, f"pythonnet 加载 .NET 运行时失败（{first}）"
    # 打包里少了顶层 clr.py：pythonnet.load() 初始化 Python.Runtime.dll 时
    # 会把 clr 装进 sys.modules，之后 import clr 就能拿到。
    ok, why = _self_heal_clr()
    if ok:
        return True, why
    return False, f"打包里没有 clr 模块（{first}；自愈失败：{why}）"


def runtime_available() -> bool:
    """本机能不能起新界面（没有就别起，否则只会卡在黑窗口）。"""
    return probe_runtime()[0]


if __name__ == "__main__":
    sys.exit(run_supervised() or 0)
