"""Tk 界面同样把 v2 签名留到解压那一次读取里验。"""

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_HERE))

import stubs  # noqa: E402

from app.core import eapack as ea  # noqa: E402
from app.core.packio import _extract_all_members  # noqa: E402

SETTINGS = {"schema": 1, "strategies": {"mods": "replace"}}


def make_signed_zip(tmp: Path) -> Path:
    path = tmp / "signed.eapack"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ea_settings.json", json.dumps(SETTINGS))
        zf.writestr("changelog.md", "# 更新\n- 修好了\n")
        zf.writestr("overrides/mods/a.jar", "AAA")
    ea.append_manifest_with_signature(
        path, SETTINGS, {"schema": 1, "created_at": "2026-12-15"}, True)
    return path


class TkDeferredSignatureCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from test_fixes import _install_stubs
        _install_stubs()
        cls._tmp = tempfile.TemporaryDirectory(prefix="easier-tksig-")
        cls._restore = stubs.isolate_user_dirs(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._restore()
        cls._tmp.cleanup()

    def setUp(self):
        import main as main_mod
        from app.ui.main_window import MainWindow
        AppBase, _dnd = main_mod._pick_app_base()
        WindowClass = type("WindowClass", (MainWindow, AppBase), {})
        self.app = WindowClass()
        self.pv = self.app.player_view
        self.tmp = Path(tempfile.mkdtemp(prefix="pe-tksig-"))

    def tearDown(self):
        try:
            self.app.destroy()
        except Exception:                                # noqa: BLE001, S110
            pass

    def test_drop_pack_defers_signature_and_scan_logs_ok(self):
        pack = make_signed_zip(self.tmp)
        logs = []
        self.pv.log.log = lambda level, msg: logs.append(str(msg))
        with mock.patch.object(ea, "verify_signature",
                               side_effect=AssertionError("导入不该读整包验签")):
            self.pv._on_update_pack_dropped([pack])
        self.assertEqual(self.pv._signature_state, "pending")
        self.assertTrue(any("比对解压时校验" in m for m in logs), logs)
        self.assertIsNotNone(self.pv._sig_ctx)

        # 解压时顺手算摘要 → 验签通过
        out = self.tmp / "out"
        out.mkdir()
        digests: dict = {}
        _extract_all_members(pack, out, None, "", content_digest=digests)
        self.pv._extract_error = []
        self.pv.ui_post = lambda fn, *a, **k: fn(*a, **k)   # 测试里同步落日志
        self.pv._check_pending_signature(digests)
        self.assertEqual(self.pv._signature_state, "ok")
        self.assertTrue(any("完整性校验通过" in m for m in logs), logs)
        self.assertEqual(self.pv._extract_error, [])

    def test_tampered_digests_block_apply(self):
        pack = make_signed_zip(self.tmp)
        self.pv.log.log = lambda level, msg: None
        self.pv._on_update_pack_dropped([pack])
        self.pv._extract_error = []
        digests = {
            "ea_settings.json": (2, hashlib.sha1(b"{}").hexdigest()),
            "overrides/mods/a.jar": (3, hashlib.sha1(b"BBB").hexdigest()),
            "ea_manifest.json": (2, hashlib.sha1(b"{}").hexdigest()),
        }
        self.pv.ui_post = lambda fn, *a, **k: fn(*a, **k)
        self.pv._check_pending_signature(digests)
        self.assertNotIn(self.pv._signature_state, ("ok", "pending"))
        self.assertTrue(
            any("完整性校验未通过" in m for m in self.pv._extract_error),
            f"验签失败必须进 _extract_error（应用前会被 _wait_extracted 拦下）："
            f"{self.pv._extract_error}")

    def test_failed_signature_is_rechecked_on_next_scan(self):
        """回归：验签失败后状态是失败原因（不是 pending），重扫不能跳过校验。"""
        pack = make_signed_zip(self.tmp)
        self.pv.log.log = lambda level, msg: None
        self.pv._on_update_pack_dropped([pack])
        self.pv._extract_error = []
        self.pv.ui_post = lambda fn, *a, **k: fn(*a, **k)
        digests = {
            "ea_settings.json": (2, hashlib.sha1(b"{}").hexdigest()),
            "overrides/mods/a.jar": (3, hashlib.sha1(b"BBB").hexdigest()),
            "ea_manifest.json": (2, hashlib.sha1(b"{}").hexdigest()),
        }
        self.pv._check_pending_signature(digests)
        self.assertTrue(any("完整性校验未通过" in m
                            for m in self.pv._extract_error))
        # 重扫会把 _extract_error 清空，再验一次仍然必须失败
        self.pv._extract_error = []
        self.pv._check_pending_signature(digests)
        self.assertTrue(any("完整性校验未通过" in m
                            for m in self.pv._extract_error),
                        "重扫不能丢弃上一次的验签失败状态并跳过校验")


if __name__ == "__main__":
    unittest.main()
