"""WebView2 运行时检测：用户级安装（%LOCALAPPDATA%）不能漏。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.ui_web import host as host_mod
from app.ui_web import launch as launch_mod


class RuntimeAvailableCase(unittest.TestCase):
    def test_localappdata_install_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = (Path(tmp) / "Microsoft" / "EdgeWebView" / "Application"
                   / "120.0.1" / "msedgewebview2.exe")
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"x")
            env = {"LOCALAPPDATA": tmp, "ProgramFiles": "", "ProgramFiles(x86)": ""}
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(launch_mod.sys, "platform", "win32"), \
                    mock.patch.object(host_mod.sys, "platform", "win32"):
                self.assertTrue(launch_mod.runtime_available())
                self.assertTrue(host_mod.runtime_available())

    def test_no_runtime_is_false(self):
        """三处都找不到才判"没有"：目录、注册表、Edge 本体。

        注意要同时屏蔽注册表检测 —— 在真的 Windows 机器上（CI runner）注册表里
        本来就有 WebView2，不屏蔽的话这条用例测的就不是"没有运行时"这个分支。
        """
        with tempfile.TemporaryDirectory() as tmp:
            env = {"LOCALAPPDATA": tmp, "ProgramFiles": "", "ProgramFiles(x86)": ""}
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(launch_mod.sys, "platform", "win32"), \
                    mock.patch.object(host_mod.sys, "platform", "win32"), \
                    mock.patch.object(launch_mod, "_runtime_from_registry", lambda: ""):
                ok, why = launch_mod.probe_runtime()
                self.assertFalse(ok, why)
                self.assertFalse(launch_mod.runtime_available())
                self.assertFalse(host_mod.runtime_available())


if __name__ == "__main__":
    unittest.main()
