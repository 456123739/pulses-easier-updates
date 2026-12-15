"""角色切换：真正的忙流程立刻拒绝；只有"工作线程收尾中"才等一等。"""

import sys
import threading
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_ROOT))

from app.ui_web.api import ApiError  # noqa: E402
from app.ui_web.controller import AppController  # noqa: E402
from app.ui_web.events import EventBus  # noqa: E402


class RoleSwitchCase(unittest.TestCase):
    def setUp(self):
        self.ctl = AppController(EventBus())

    def test_waits_for_finishing_flow_thread_then_switches(self):
        """刚推完 done、线程还在刷新快照：等它退出再切，而不是直接报 BUSY。"""
        self.ctl.flow.phase = "done"

        def finish():
            time.sleep(0.15)

        t = threading.Thread(target=finish)
        t.start()
        self.ctl.flow._thread = t
        try:
            res = self.ctl.set_role("developer")
            self.assertEqual(res["role"], "developer")
            self.assertFalse(t.is_alive())
        finally:
            t.join()

    def test_rejects_immediately_when_flow_is_actively_busy(self):
        self.ctl.flow.phase = "scan"
        t0 = time.monotonic()
        with self.assertRaises(ApiError) as cm:
            self.ctl.set_role("developer")
        self.assertEqual(cm.exception.code, "BUSY")
        self.assertLess(time.monotonic() - t0, 0.8,
                        "真正在忙的流程应立即拒绝，不应白等 2 秒")
        self.assertEqual(self.ctl.snapshot()["role"], "player")

    def test_rejects_immediately_when_dev_is_exporting(self):
        self.ctl.dev.phase = "exporting"
        t0 = time.monotonic()
        with self.assertRaises(ApiError) as cm:
            self.ctl.set_role("developer")
        self.assertEqual(cm.exception.code, "BUSY")
        self.assertLess(time.monotonic() - t0, 0.8)

    def test_switching_to_current_role_needs_no_wait(self):
        self.ctl.flow.phase = "scan"
        self.assertEqual(self.ctl.set_role("player")["role"], "player")


if __name__ == "__main__":
    unittest.main()
