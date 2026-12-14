"""pythonnet（clr）自检：别再把"能修的打包缺口"包装成一句"缺 pythonnet"。

玩家反馈：装了 WebView2 还是兼容界面，诊断文件里只有"缺少 pythonnet"——
既没说是模块没进包、也没说是 .NET 运行时加载失败，等于没有信息。
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.ui_web import launch

ROOT = Path(__file__).resolve().parents[1]


class ClrProbeCase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(launch, "_on_windows", lambda: True)
        p.start()
        self.addCleanup(p.stop)

    def test_ok_when_clr_imports(self):
        with mock.patch.object(launch, "_try_import_clr", lambda: object()):
            ok, why = launch.clr_probe()
        self.assertTrue(ok)
        self.assertIn("就绪", why)

    def test_missing_module_is_self_healed(self):
        """顶层 clr.py 没进包时，直接 load 运行时就能补上。"""
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ModuleNotFoundError("No module named 'clr'")
            return object()

        with mock.patch.object(launch, "_try_import_clr", flaky), \
                mock.patch.object(launch, "_self_heal_clr",
                                  lambda: (True, "pythonnet 就绪（自愈）")):
            ok, why = launch.clr_probe()
        self.assertTrue(ok, why)
        self.assertIn("自愈", why)

    def test_missing_module_and_failed_heal_says_what_is_missing(self):
        def boom():
            raise ModuleNotFoundError("No module named 'clr'")

        with mock.patch.object(launch, "_try_import_clr", boom), \
                mock.patch.object(launch, "_self_heal_clr",
                                  lambda: (False, "RuntimeError: no runtime")):
            ok, why = launch.clr_probe()
        self.assertFalse(ok)
        self.assertIn("clr 模块", why)
        self.assertIn("no runtime", why, "自愈失败的原因也要带上")

    def test_runtime_load_failure_is_reported_verbatim(self):
        """.NET 运行时加载失败 ≠ 模块缺失：报错要原样给用户/我们看。"""
        def boom():
            raise RuntimeError("Failed to initialize Python.Runtime.dll")

        heal = mock.Mock(side_effect=AssertionError("不该被调用"))
        with mock.patch.object(launch, "_try_import_clr", boom), \
                mock.patch.object(launch, "_self_heal_clr", heal):
            ok, why = launch.clr_probe()
        self.assertFalse(ok)
        self.assertIn("Failed to initialize Python.Runtime.dll", why)
        self.assertIn(".NET 运行时", why)
        heal.assert_not_called()

    def test_non_windows_needs_nothing(self):
        with mock.patch.object(launch, "_on_windows", lambda: False):
            ok, why = launch.clr_probe()
        self.assertTrue(ok)
        self.assertIn("非 Windows", why)


class SelfCheckCommandCase(unittest.TestCase):
    """`--self-check`：用户和 CI 都靠它一次性问清依赖。"""

    def test_writes_json_and_reports_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp,
                   "PULSES_UI": "tk"}
            env.pop("PULSES_FORCE_WEB", None)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "--self-check"],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
            data = json.loads((Path(tmp) / "logs" / "self-check.json")
                              .read_text(encoding="utf-8"))
            self.assertTrue(data["webview2"]["ok"])
            self.assertTrue(data["pythonnet"]["ok"])
            self.assertIn("version", data)
            self.assertIn("pywebview", data)
            self.assertIn("pythonnet", proc.stdout)


if __name__ == "__main__":
    unittest.main()
