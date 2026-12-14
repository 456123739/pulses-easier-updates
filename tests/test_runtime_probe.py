"""「到底能不能起新界面」的判断：别再"装了运行时还说没有"。

玩家反馈过：已经装了 Microsoft Edge WebView2 Runtime，程序还是退回兼容界面。
这类误判要么是只查了某个目录、要么是打包缺 pythonnet —— 判断逻辑必须给出
人能读的原因，并且承认注册表 / Edge 本体这两种安装形态。
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

from app.ui_web import launch


class ProbeRuntimeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(__import__("tempfile").mkdtemp(prefix="pe-wv2-"))
        # 默认：非 Windows，直接可用
        self.p = mock.patch.object(launch, "_on_windows", lambda: True)
        self.p.start()
        self.addCleanup(self.p.stop)

    def _with_bases(self, **bases):
        env = {"LOCALAPPDATA": "", "ProgramFiles(x86)": "", "ProgramFiles": ""}
        env.update({k: str(v) if v else "" for k, v in bases.items()})
        patcher = mock.patch.dict(launch.os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_runtime(self, base: Path) -> Path:
        sub = base / "Microsoft" / "EdgeWebView" / "Application" / "120.0.1"
        sub.mkdir(parents=True)
        (sub / "msedgewebview2.exe").write_bytes(b"MZ")
        return sub

    def test_machine_wide_install_is_found(self):
        self._make_runtime(self.tmp)
        self._with_bases(**{"ProgramFiles(x86)": self.tmp})
        with mock.patch.object(launch, "_runtime_from_registry", lambda: ""):
            ok, why = launch.probe_runtime()
        self.assertTrue(ok, why)
        self.assertIn("EdgeWebView", why)

    def test_per_user_install_is_found(self):
        self._make_runtime(self.tmp)
        self._with_bases(LOCALAPPDATA=self.tmp)
        with mock.patch.object(launch, "_runtime_from_registry", lambda: ""):
            ok, why = launch.probe_runtime()
        self.assertTrue(ok, why)

    def test_registry_only_install_counts(self):
        """文件不在常见目录、但注册表登记了版本：也要认。"""
        self._with_bases()
        with mock.patch.object(launch, "_runtime_from_registry",
                               lambda: "120.0.2210.144"):
            ok, why = launch.probe_runtime()
        self.assertTrue(ok, why)
        self.assertIn("120.0.2210.144", why)

    def test_edge_browser_shell_is_tried(self):
        edge = self.tmp / "Microsoft" / "Edge" / "Application" / "120"
        edge.mkdir(parents=True)
        self._with_bases(**{"ProgramFiles(x86)": self.tmp})
        with mock.patch.object(launch, "_runtime_from_registry", lambda: ""):
            ok, why = launch.probe_runtime()
        self.assertTrue(ok, why)
        self.assertIn("Edge", why)

    def test_missing_runtime_explains_where_it_looked(self):
        self._with_bases(**{"ProgramFiles(x86)": self.tmp})
        with mock.patch.object(launch, "_runtime_from_registry", lambda: ""):
            ok, why = launch.probe_runtime()
        self.assertFalse(ok)
        self.assertIn("WebView2", why)
        self.assertIn("LOCALAPPDATA", why)

    def test_empty_runtime_dir_is_reported_precisely(self):
        root = self.tmp / "Microsoft" / "EdgeWebView" / "Application"
        (root / "120").mkdir(parents=True)
        self._with_bases(**{"ProgramFiles(x86)": self.tmp})
        with mock.patch.object(launch, "_runtime_from_registry", lambda: ""):
            ok, why = launch.probe_runtime()
        self.assertFalse(ok)
        self.assertIn("EdgeWebView", why, "要说清是目录在但缺 exe")

    def test_force_env_skips_detection(self):
        self._with_bases()
        with mock.patch.dict(launch.os.environ, {"PULSES_FORCE_WEB": "1"}):
            ok, why = launch.probe_runtime()
        self.assertTrue(ok)
        self.assertIn("PULSES_FORCE_WEB", why)

    def test_non_windows_is_always_available(self):
        with mock.patch.object(launch, "_on_windows", lambda: False):
            ok, why = launch.probe_runtime()
        self.assertTrue(ok)
        self.assertIn("非 Windows", why)


if __name__ == "__main__":
    unittest.main()
