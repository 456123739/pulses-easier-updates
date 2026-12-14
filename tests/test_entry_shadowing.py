"""启动入口的两道回归：函数内 import 遮蔽模块名、Tk 回退路径能真的跑。

背景：`main()` 的 finally 里曾有一句 `import os`，把 `os` 变成局部变量，
于是函数开头 `os.environ["PULSES_WEB_FALLBACK"] = ...` 在**WebView2 缺失、
退回旧界面**的机器上直接 `UnboundLocalError` —— 正常机器一切正常，
只有"该回退"的那批玩家打不开软件。
"""

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import main as entry

_ROOT = Path(__file__).resolve().parents[1]


class ShadowedImportCase(unittest.TestCase):
    def test_no_function_imports_a_name_it_uses_earlier(self):
        """全仓扫一遍：函数里 import X 之后又把 X 当局部变量用在更早的行。"""
        sys.path.insert(0, str(_ROOT / "scripts" / "dev"))
        try:
            import check_shadowed_imports as chk
        finally:
            sys.path.pop(0)
        bad = chk.scan([str(_ROOT / "app"), str(_ROOT / "main.py"),
                        str(_ROOT / "scripts")])
        self.assertEqual(bad, [], "有函数在 import 之前就用了同名局部变量")


class FallbackEntryCase(unittest.TestCase):
    """把 main() 跑到"退回 Tk"的那条路上，不能抛 UnboundLocalError。"""

    def _run_main(self):
        calls = {}

        class FakeApp:
            def __init__(self):
                calls["created"] = True

            def prepare_offscreen_warmup(self):
                pass

            def withdraw(self):
                pass

            def winfo_viewable(self):
                return True

            def after(self, *_a, **_k):
                pass

            def mainloop(self):
                calls["loop"] = True

            def on_exit_cleanup(self):
                calls["cleanup"] = True

            def on_boot_done(self):
                pass

            def deiconify(self):
                pass

            def lift(self):
                pass

            def focus_force(self):
                pass

            def get_boot_tasks(self):
                return []

        fake_ui = types.ModuleType("app.ui.main_window")
        fake_ui.MainWindow = FakeApp
        with mock.patch.dict(sys.modules, {"app.ui.main_window": fake_ui}), \
                mock.patch.object(entry, "_WEB_FALLBACK_REASON", "WebView2 未安装"), \
                mock.patch.object(entry, "_setup_frozen_logging", lambda: None), \
                mock.patch.object(entry, "_pick_app_base", lambda: (object, True)), \
                mock.patch("os._exit") as exit_mock, \
                mock.patch.dict(os.environ, {}, clear=False):
            entry.main()
            reason = os.environ.get("PULSES_WEB_FALLBACK")
        return calls, exit_mock, reason

    def test_fallback_reason_is_exported_without_crashing(self):
        calls, exit_mock, reason = self._run_main()
        self.assertTrue(calls.get("created"), "主窗口应被创建")
        self.assertTrue(calls.get("loop"), "应进入 mainloop")
        self.assertTrue(calls.get("cleanup"), "退出前要清理解压副本")
        exit_mock.assert_called_once_with(0)
        self.assertEqual(reason, "WebView2 未安装",
                         "回退原因要传给 Tk 主窗口，不能因为局部变量遮蔽而崩")


if __name__ == "__main__":
    unittest.main()
